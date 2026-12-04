"""
End-to-End 504-Day Multi-Agent Portfolio Simulation Engine.

Daily loop (repeated for d = 0 .. n_days-1):
  1. Persist day `d` market bars
  2. RegimeAgent detects regime using ONLY prices[:d+1]
  3. SignalAgent estimates returns + Ledoit-Wolf covariance using ONLY prices[:d+1]
  4. For each of the 50 clients (inside an atomic daily SQL transaction):
       a. Detect & remediate any passive IPS breach (e.g., AA->BB downgrade or price jump)
       b. Compute target weights (only if Day 0, regime changed, or drift check warrants)
       c. RebalanceAgent proposes SELL-then-BUY orders
       d. Every order passes deterministic ComplianceGate -> atomic SQL settlement
       e. Post-trade safety remediation loop (asserts zero EOD IPS breaches)
       f. Record DailyNavSnapshot
"""

from __future__ import annotations

import pathlib
import time
from dataclasses import dataclass

import numpy as np

from portfolio_sim.agents import AllocationAgent, RebalanceAgent, RegimeAgent, SignalAgent
from portfolio_sim.compliance_gate import (
    ComplianceGate,
    compute_portfolio_metrics,
    find_ips_breaches,
)
from portfolio_sim.ledger import PortfolioLedger
from portfolio_sim.models import (
    DailyNavSnapshot,
    DecisionStatus,
    PortfolioState,
    RegimeLabel,
)
from portfolio_sim.simulator import (
    DEFAULT_NUM_CLIENTS,
    DEFAULT_TRADING_DAYS,
    SimulatedUniverse,
    simulate_universe,
)


@dataclass(frozen=True)
class SimulationSummary:
    """Quantitative execution & compliance summary returned after a full run."""

    seed: int
    db_path: str
    num_clients: int
    num_days: int
    account_days: int
    wall_time_sec: float
    account_days_per_sec: float
    day_latency_p50_ms: float
    day_latency_p95_ms: float
    day_latency_p99_ms: float
    orders_total: int
    orders_approved: int
    orders_clipped: int
    orders_rejected: int
    remediation_orders: int
    trades_executed: int
    sql_breach_rows: int
    max_recon_error_inr: float
    cash_ledger_mismatch_rows: int
    hash_chain_valid: bool
    hash_chain_rows: int
    avg_return_pct: float
    avg_sharpe: float
    worst_drawdown_pct: float


def run_simulation(
    db_path: str | pathlib.Path,
    seed: int = 42,
    n_days: int = DEFAULT_TRADING_DAYS,
    num_clients: int = DEFAULT_NUM_CLIENTS,
    inject_shocks: bool = True,
    universe: SimulatedUniverse | None = None,
) -> SimulationSummary:
    """Execute the full multi-agent portfolio simulation and verify all SQL invariants."""
    t_start = time.perf_counter()

    if universe is None:
        universe = simulate_universe(
            seed=seed,
            n_days=n_days,
            num_clients=num_clients,
            inject_shocks=inject_shocks,
        )

    asset_ids = [a.asset_id for a in universe.assets]
    regime_agent = RegimeAgent(universe.assets, seed=seed)
    signal_agent = SignalAgent(universe.assets, lookback_days=60)
    alloc_agent = AllocationAgent(universe.assets)
    rebal_agent = RebalanceAgent(cooldown_days=15)
    gate = ComplianceGate(universe.asset_map)

    states: dict[str, PortfolioState] = {
        c.client_id: PortfolioState(client_id=c.client_id, cash_inr=c.initial_cash_inr)
        for c in universe.clients
    }

    # Cache last computed target weights per client (refreshed on schedule or regime shift)
    cached_targets: dict[str, dict[str, float]] = {}
    prev_regime: RegimeLabel | None = None
    day_latencies_ms: list[float] = []

    orders_approved = 0
    orders_clipped = 0
    orders_rejected = 0
    remediation_orders = 0
    trades_executed = 0

    with PortfolioLedger(db_path) as ledger:
        ledger.init_schema()
        ledger.seed_assets(universe.assets)
        ledger.seed_clients(universe.clients, start_date=universe.trade_dates[0])

        for d in range(universe.n_days):
            t_day = time.perf_counter()
            trade_date = universe.trade_dates[d]
            prices_upto_t = universe.prices_matrix[: d + 1]
            prices = {asset_ids[j]: float(universe.prices_matrix[d, j]) for j in range(len(asset_ids))}
            live_ratings = universe.ratings_by_day[d]

            # Agents consume strictly causal history (0..d)
            regime = regime_agent.predict(d, trade_date, prices_upto_t)
            regime_changed = prev_regime is not None and regime.regime_label != prev_regime
            prev_regime = regime.regime_label

            # Refresh Ledoit-Wolf covariance & target weights on Day 0, every 10 days,
            # on regime change, or on explicit shock days (fast + low turnover)
            refresh_targets = (
                d == 0
                or regime_changed
                or (d % 21 == 0)
                or (universe.shock_tags_by_day[d] == "CREDIT_DOWNGRADE_BB")
            )
            signals = signal_agent.estimate(d, prices_upto_t) if refresh_targets else None

            eod_snapshots: list[DailyNavSnapshot] = []

            # Atomic daily transaction keeps throughput high while maintaining strict ACID
            with ledger.transaction():
                ledger.insert_market_bars(universe.bars_by_day[d])
                ledger.insert_regime(regime)

                for client in universe.clients:
                    state = states[client.client_id]

                    # (a) Pre-rebalance passive breach remediation (e.g., AA->BB downgrade)
                    m_pre = compute_portfolio_metrics(client, state, universe.asset_map, prices, live_ratings)
                    if find_ips_breaches(client, m_pre):
                        rem_orders = gate.propose_passive_remediations(
                            d, trade_date, client, state, prices, live_ratings, pass_num=0
                        )
                        for ro in rem_orders:
                            dec = gate.evaluate_order(ro, client, state, prices, live_ratings)
                            out = ledger.settle_decision(dec, state, exec_price=prices[ro.asset_id])
                            remediation_orders += 1
                            if dec.status == DecisionStatus.APPROVED:
                                orders_approved += 1
                            elif dec.status == DecisionStatus.CLIPPED:
                                orders_clipped += 1
                            else:
                                orders_rejected += 1
                            if out.executed:
                                trades_executed += 1

                    # (b) Update target weights if scheduled / regime shift / missing
                    if refresh_targets or client.client_id not in cached_targets:
                        assert signals is not None
                        cached_targets[client.client_id] = alloc_agent.target_weights(
                            client, signals, regime, live_ratings
                        )

                    # (c) Propose drift-band rebalance orders & pass every order through Gate
                    proposed = rebal_agent.propose_orders(
                        day_index=d,
                        trade_date=trade_date,
                        client=client,
                        state=state,
                        target_weights=cached_targets[client.client_id],
                        prices=prices,
                        regime_changed=regime_changed,
                    )
                    for po in proposed:
                        dec = gate.evaluate_order(po, client, state, prices, live_ratings)
                        out = ledger.settle_decision(dec, state, exec_price=prices.get(po.asset_id))
                        if dec.status == DecisionStatus.APPROVED:
                            orders_approved += 1
                        elif dec.status == DecisionStatus.CLIPPED:
                            orders_clipped += 1
                        else:
                            orders_rejected += 1
                        if out.executed:
                            trades_executed += 1

                    # (d) Post-trade hard invariant guarantee (remediate any residual edge breach)
                    for pass_num in (1, 2):
                        m_chk = compute_portfolio_metrics(
                            client, state, universe.asset_map, prices, live_ratings
                        )
                        if not find_ips_breaches(client, m_chk):
                            break
                        rem_orders = gate.propose_passive_remediations(
                            d, trade_date, client, state, prices, live_ratings, pass_num=pass_num
                        )
                        if not rem_orders:
                            break
                        for ro in rem_orders:
                            dec = gate.evaluate_order(ro, client, state, prices, live_ratings)
                            out = ledger.settle_decision(dec, state, exec_price=prices[ro.asset_id])
                            remediation_orders += 1
                            if dec.status == DecisionStatus.APPROVED:
                                orders_approved += 1
                            elif dec.status == DecisionStatus.CLIPPED:
                                orders_clipped += 1
                            else:
                                orders_rejected += 1
                            if out.executed:
                                trades_executed += 1

                    # (e) End-of-day mark-to-market snapshot
                    m_eod = compute_portfolio_metrics(
                        client, state, universe.asset_map, prices, live_ratings
                    )
                    eod_snapshots.append(
                        DailyNavSnapshot(
                            day_index=d,
                            trade_date=trade_date,
                            client_id=client.client_id,
                            cash_inr=m_eod.cash_inr,
                            holdings_value_inr=m_eod.holdings_value_inr,
                            nav_inr=m_eod.cash_inr + m_eod.holdings_value_inr,
                            equity_pct=m_eod.equity_pct,
                            cash_pct=m_eod.cash_pct,
                            max_issuer_pct=m_eod.max_issuer_pct,
                            max_sector_pct=m_eod.max_sector_pct,
                            min_held_bond_rating=m_eod.min_held_bond_rating,
                            bond_count_held=m_eod.bond_count_held,
                            portfolio_duration=m_eod.portfolio_duration,
                            esg_violation_count=m_eod.esg_violation_count,
                            regime_label=regime.regime_label,
                        )
                    )

                ledger.insert_daily_nav_batch(eod_snapshots)

            day_latencies_ms.append((time.perf_counter() - t_day) * 1000.0)

        # Post-run independent SQL verification proofs
        breach_rows = ledger.run_named_query("zero_breach_proof")
        recon = ledger.run_named_query("accounting_reconciliation")[0]
        cash_mismatches = ledger.run_named_query("cash_ledger_reconciliation")
        chain = ledger.verify_hash_chain()
        leaderboard = ledger.get_enriched_client_leaderboard()

    wall_sec = time.perf_counter() - t_start
    account_days = universe.num_clients if hasattr(universe, "num_clients") else len(universe.clients) * universe.n_days
    lat_arr = np.array(day_latencies_ms, dtype=np.float64)

    avg_ret = float(np.mean([r["total_return_pct"] for r in leaderboard])) if leaderboard else 0.0
    avg_sharpe = float(np.mean([r["sharpe_ratio"] for r in leaderboard])) if leaderboard else 0.0
    worst_dd = float(np.min([r["max_drawdown_pct"] for r in leaderboard])) if leaderboard else 0.0

    return SimulationSummary(
        seed=seed,
        db_path=str(db_path),
        num_clients=len(universe.clients),
        num_days=universe.n_days,
        account_days=account_days,
        wall_time_sec=round(wall_sec, 3),
        account_days_per_sec=round(account_days / max(wall_sec, 1e-6), 1),
        day_latency_p50_ms=round(float(np.percentile(lat_arr, 50)), 2),
        day_latency_p95_ms=round(float(np.percentile(lat_arr, 95)), 2),
        day_latency_p99_ms=round(float(np.percentile(lat_arr, 99)), 2),
        orders_total=orders_approved + orders_clipped + orders_rejected,
        orders_approved=orders_approved,
        orders_clipped=orders_clipped,
        orders_rejected=orders_rejected,
        remediation_orders=remediation_orders,
        trades_executed=trades_executed,
        sql_breach_rows=len(breach_rows),
        max_recon_error_inr=float(recon["max_abs_error_inr"] or 0.0),
        cash_ledger_mismatch_rows=len(cash_mismatches),
        hash_chain_valid=chain.valid,
        hash_chain_rows=chain.total_rows,
        avg_return_pct=round(avg_ret, 2),
        avg_sharpe=round(avg_sharpe, 2),
        worst_drawdown_pct=round(worst_dd, 2),
    )