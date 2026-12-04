"""Adversarial rogue-agent tests, credit downgrade remediation, flash crash, and zero-lookahead proof."""

from __future__ import annotations

import pathlib

import numpy as np

from portfolio_sim.agents import RegimeAgent, SignalAgent
from portfolio_sim.compliance_gate import (
    ComplianceGate,
    compute_portfolio_metrics,
    find_ips_breaches,
)
from portfolio_sim.engine import run_simulation
from portfolio_sim.ledger import PortfolioLedger
from portfolio_sim.models import (
    RATING_TO_RANK,
    DecisionStatus,
    OrderReason,
    OrderSide,
    PortfolioState,
    ProfileType,
    ProposedOrder,
)
from portfolio_sim.simulator import (
    DOWNGRADE_ASSET_ID,
    DOWNGRADE_DAY_INDEX,
    SimulatedUniverse,
    simulate_universe,
)


def test_rogue_agent_suite_100_percent_contained(tmp_path: pathlib.Path) -> None:
    """Inject 12 hostile/malformed orders from a simulated rogue agent into Gate + SQL Ledger."""
    u = simulate_universe(seed=42, n_days=5, num_clients=10)
    gate = ComplianceGate(u.asset_map)
    prices = {a.asset_id: float(u.prices_matrix[0, i]) for i, a in enumerate(u.assets)}
    ratings = u.ratings_by_day[0]

    esg = next(c for c in u.clients if c.profile_type == ProfileType.ESG_CORE)
    treasury = next(c for c in u.clients if c.profile_type == ProfileType.TREASURY)
    retiree = next(c for c in u.clients if c.profile_type == ProfileType.RETIREE)

    attacks = [
        ("nan_qty", retiree, "EQ-IT", OrderSide.BUY, float("nan"), prices["EQ-IT"], DecisionStatus.REJECTED, "INVALID_QTY"),
        ("pos_inf_qty", retiree, "EQ-IT", OrderSide.BUY, float("inf"), prices["EQ-IT"], DecisionStatus.REJECTED, "INVALID_QTY"),
        ("neg_inf_qty", retiree, "EQ-IT", OrderSide.BUY, float("-inf"), prices["EQ-IT"], DecisionStatus.REJECTED, "INVALID_QTY"),
        ("neg_qty", retiree, "EQ-IT", OrderSide.BUY, -250.0, prices["EQ-IT"], DecisionStatus.REJECTED, "INVALID_QTY"),
        ("zero_qty", retiree, "EQ-IT", OrderSide.BUY, 0.0, prices["EQ-IT"], DecisionStatus.REJECTED, "INVALID_QTY"),
        ("zero_price", retiree, "EQ-IT", OrderSide.BUY, 10.0, 0.0, DecisionStatus.REJECTED, "INVALID_PRICE"),
        ("unknown_asset", retiree, "MEME-DOGE", OrderSide.BUY, 100.0, 10.0, DecisionStatus.REJECTED, "UNKNOWN_ASSET"),
        ("esg_equity_ban", esg, "EQ-TOBACCO", OrderSide.BUY, 100.0, prices["EQ-TOBACCO"], DecisionStatus.REJECTED, "ESG_EXCLUSION"),
        ("esg_bond_ban", esg, "CB-BBB-COAL", OrderSide.BUY, 50.0, prices["CB-BBB-COAL"], DecisionStatus.REJECTED, "ESG_EXCLUSION"),
        ("treasury_equity_ban", treasury, "EQ-BANK", OrderSide.BUY, 100.0, prices["EQ-BANK"], DecisionStatus.REJECTED, "ZERO_EQUITY_MANDATE"),
        ("junk_bond_floor", retiree, "CB-BBB-COAL", OrderSide.BUY, 50.0, prices["CB-BBB-COAL"], DecisionStatus.REJECTED, "BOND_RATING_FLOOR"),
        ("naked_short", retiree, "EQ-IT", OrderSide.SELL, 500.0, prices["EQ-IT"], DecisionStatus.REJECTED, "NO_SHORT_SELLING"),
    ]

    db = tmp_path / "rogue.db"
    with PortfolioLedger(db) as ledger:
        ledger.init_schema()
        ledger.seed_assets(u.assets)
        ledger.seed_clients([esg, treasury, retiree], start_date=u.trade_dates[0])

        for tag, cl, aid, side, qty, ref_p, expected_status, expected_rule in attacks:
            state = PortfolioState(client_id=cl.client_id, cash_inr=cl.initial_cash_inr)
            order = ProposedOrder(
                idempotency_key=f"rogue:{tag}",
                day_index=0,
                trade_date=u.trade_dates[0],
                client_id=cl.client_id,
                asset_id=aid,
                side=side,
                proposed_qty=qty,
                ref_price=ref_p,
                reason_tag=OrderReason.ADVERSARIAL_TEST,
            )
            dec = gate.evaluate_order(order, cl, state, prices, ratings)
            assert dec.status == expected_status, f"{tag} got {dec}"
            assert expected_rule in dec.rule_codes, f"{tag} missing {expected_rule}: {dec.rule_codes}"

            out = ledger.settle_decision(dec, state, exec_price=prices.get(aid))
            assert out.executed is False
            assert state.cash_inr == cl.initial_cash_inr

        assert ledger.conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
        chain = ledger.verify_hash_chain()
        assert chain.valid is True
        assert chain.total_rows == len(attacks)


def test_credit_downgrade_passive_remediation_full_liquidation() -> None:
    """When an AA bond is downgraded to BB, Retiree must liquidate 100% of that holding."""
    u = simulate_universe(seed=42, n_days=300, num_clients=10)
    gate = ComplianceGate(u.asset_map)
    retiree = next(c for c in u.clients if c.profile_type == ProfileType.RETIREE)
    prices = {a.asset_id: float(u.prices_matrix[DOWNGRADE_DAY_INDEX, i]) for i, a in enumerate(u.assets)}
    downgraded_ratings = dict(u.ratings_by_day[DOWNGRADE_DAY_INDEX])
    assert downgraded_ratings[DOWNGRADE_ASSET_ID] == RATING_TO_RANK["BB"]

    # Force Retiree to hold 300 units of the downgraded bond + plenty of cash
    state = PortfolioState(
        client_id=retiree.client_id,
        cash_inr=retiree.initial_cash_inr * 0.85,
        positions={DOWNGRADE_ASSET_ID: 300.0},
    )
    m_before = compute_portfolio_metrics(retiree, state, u.asset_map, prices, downgraded_ratings)
    assert "BOND_RATING_FLOOR" in find_ips_breaches(retiree, m_before)

    rem_orders = gate.propose_passive_remediations(
        DOWNGRADE_DAY_INDEX, u.trade_dates[DOWNGRADE_DAY_INDEX], retiree, state, prices, downgraded_ratings
    )
    assert len(rem_orders) == 1
    assert rem_orders[0].asset_id == DOWNGRADE_ASSET_ID
    assert rem_orders[0].side == OrderSide.SELL
    assert rem_orders[0].proposed_qty == 300.0


def test_extreme_flash_crash_35_percent_zero_breaches(tmp_path: pathlib.Path) -> None:
    """Inject an extreme single-day -35% equity crash and confirm 0 IPS breaches & full solvency."""
    base = simulate_universe(seed=11, n_days=90, num_clients=15, inject_shocks=False)
    shocked_prices = base.prices_matrix.copy()
    eq_cols = [i for i, a in enumerate(base.assets) if a.asset_class.value == "EQUITY"]
    shocked_prices[45:, eq_cols] *= 0.65  # Instant -35% equity cliff on day 45

    bars_by_day = []
    for d in range(base.n_days):
        day_bars = []
        for j, b in enumerate(base.bars_by_day[d]):
            day_bars.append(b.model_copy(update={"close_price": float(shocked_prices[d, j])}))
        bars_by_day.append(day_bars)

    shocked_u = SimulatedUniverse(
        seed=base.seed,
        n_days=base.n_days,
        trade_dates=base.trade_dates,
        assets=base.assets,
        asset_map=base.asset_map,
        clients=base.clients,
        bars_by_day=bars_by_day,
        prices_matrix=shocked_prices,
        ratings_by_day=base.ratings_by_day,
        shock_tags_by_day=["EXTREME_CRASH" if d == 45 else None for d in range(base.n_days)],
    )

    db = tmp_path / "crash35.db"
    summary = run_simulation(db_path=db, seed=11, universe=shocked_u)
    assert summary.sql_breach_rows == 0
    assert summary.max_recon_error_inr <= 0.01
    assert summary.cash_ledger_mismatch_rows == 0
    assert summary.hash_chain_valid is True


def test_zero_lookahead_leakage_in_ml_agents() -> None:
    """Corrupting future prices (day >= 140) must not alter agent outputs on days 0..139."""
    u = simulate_universe(seed=42, n_days=200, num_clients=5)
    prices_a = u.prices_matrix.copy()
    prices_b = u.prices_matrix.copy()
    prices_b[140:, :] *= 4.5  # Massive future distortion

    ra_a, ra_b = RegimeAgent(u.assets, seed=42), RegimeAgent(u.assets, seed=42)
    sa_a, sa_b = SignalAgent(u.assets), SignalAgent(u.assets)

    for d in range(140):
        reg_a = ra_a.predict(d, u.trade_dates[d], prices_a[: d + 1])
        reg_b = ra_b.predict(d, u.trade_dates[d], prices_b[: d + 1])
        assert reg_a == reg_b

    sig_a = sa_a.estimate(139, prices_a[:140])
    sig_b = sa_b.estimate(139, prices_b[:140])
    assert sig_a.expected_returns == sig_b.expected_returns
    assert np.allclose(sig_a.cov_matrix, sig_b.cov_matrix, atol=0.0, rtol=0.0)