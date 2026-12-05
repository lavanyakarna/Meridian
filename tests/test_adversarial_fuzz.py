"""Adversarial fuzz & property-based invariant tests for ComplianceGate."""

from __future__ import annotations

import numpy as np
import pytest

from portfolio_sim.compliance_gate import ComplianceGate, compute_portfolio_metrics
from portfolio_sim.models import (
    TOTAL_COST_RATE,
    AssetClass,
    DecisionStatus,
    OrderSide,
    PortfolioState,
    ProposedOrder,
)
from portfolio_sim.simulator import build_asset_universe, build_clients

EPS = 1e-3
DUR_EPS = 2e-3


def _apply_trade(state: PortfolioState, asset_id: str, side: OrderSide, qty: float, price: float) -> None:
    if qty <= 0.0:
        return
    gross = qty * price
    cost = gross * TOTAL_COST_RATE
    if side == OrderSide.BUY:
        state.cash_inr -= gross + cost
        state.positions[asset_id] = state.positions.get(asset_id, 0.0) + qty
    else:
        state.cash_inr += gross - cost
        rem = state.positions.get(asset_id, 0.0) - qty
        if rem <= 1e-9:
            state.positions.pop(asset_id, None)
        else:
            state.positions[asset_id] = rem


def _assert_all_ips_invariants(client, state, asset_map, prices, ratings, tag: str) -> None:
    assert state.cash_inr >= -1e-4, f"{tag}: negative cash {state.cash_inr}"
    for aid, q in state.positions.items():
        assert q >= -1e-9, f"{tag}: negative position {aid}={q}"

    m = compute_portfolio_metrics(client, state, asset_map, prices, ratings)
    ips = client.ips
    assert m.equity_pct <= ips.max_equity_pct + EPS, f"{tag}: eq {m.equity_pct:.4f} > {ips.max_equity_pct}"
    assert m.cash_pct >= ips.min_cash_pct - EPS, f"{tag}: cash {m.cash_pct:.4f} < {ips.min_cash_pct}"
    assert m.max_issuer_pct <= ips.max_single_issuer_pct + EPS, f"{tag}: iss {m.max_issuer_pct:.4f} > {ips.max_single_issuer_pct}"
    assert m.max_sector_pct <= ips.max_sector_pct + EPS, f"{tag}: sec {m.max_sector_pct:.4f} > {ips.max_sector_pct}"
    assert m.portfolio_duration <= ips.max_portfolio_duration + DUR_EPS, f"{tag}: dur {m.portfolio_duration:.4f} > {ips.max_portfolio_duration}"
    if m.bond_count_held > 0:
        assert m.min_held_bond_rating >= ips.min_bond_rating_rank, f"{tag}: rat {m.min_held_bond_rating} < {ips.min_bond_rating_rank}"
    assert m.esg_violation_count == 0, f"{tag}: esg violations={m.esg_violation_count}"


def _base_market(assets):
    asset_map = {a.asset_id: a for a in assets}
    prices = {a.asset_id: float(getattr(a, "initial_price", 100.0)) for a in assets}
    ratings = {a.asset_id: int(a.initial_rating_rank) for a in assets}
    return asset_map, prices, ratings


def test_fuzz_1000_adversarial_orders_zero_ips_breaches() -> None:
    """Fire 1,000 extreme random orders across 20 clients; assert 0 IPS breaches."""
    rng = np.random.default_rng(2026)
    assets = build_asset_universe()
    asset_map, prices, ratings = _base_market(assets)
    asset_ids = list(asset_map.keys())
    clients = build_clients(rng, num_clients=20)
    states = {c.client_id: PortfolioState(client_id=c.client_id, cash_inr=c.initial_cash_inr) for c in clients}
    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)

    # Inject a downgraded BB bond mid-universe
    bond_ids = [a.asset_id for a in assets if a.is_bond]
    if bond_ids:
        ratings[bond_ids[-1]] = 1

    for step in range(1000):
        client = clients[int(rng.integers(0, len(clients)))]
        state = states[client.client_id]
        aid = asset_ids[int(rng.integers(0, len(asset_ids)))]
        side = OrderSide.BUY if rng.random() < 0.72 else OrderSide.SELL
        # Deliberately extreme sizes: tiny dust, normal, or 5x NAV bombs
        mode = int(rng.integers(0, 4))
        px = prices[aid]
        if mode == 0:
            qty = float(rng.uniform(0.01, 5.0))
        elif mode == 1:
            qty = float((client.initial_cash_inr * rng.uniform(0.05, 0.45)) / px)
        elif mode == 2:
            qty = float((client.initial_cash_inr * rng.uniform(1.0, 5.0)) / px)
        else:
            qty = float(rng.choice([0.0, -50.0, 1e-8]))

        order = ProposedOrder(
            idempotency_key=f"fuzz-{step}",
            day_index=step // 20,
            trade_date="2025-06-01",
            client_id=client.client_id,
            asset_id=aid,
            side=side,
            proposed_qty=qty,
            ref_price=px,
        )
        dec = gate.evaluate_order(order, client, state, prices, ratings)
        assert dec.approved_qty >= 0.0
        if dec.status != DecisionStatus.REJECTED and dec.approved_qty > 0.0:
            _apply_trade(state, aid, side, dec.approved_qty, px)
        _assert_all_ips_invariants(client, state, asset_map, prices, ratings, f"step={step} {client.client_id} {side} {aid}")


def test_fuzz_300_sells_never_create_short_position() -> None:
    """Random oversized sells and unowned sells must never exceed held quantity."""
    rng = np.random.default_rng(77)
    assets = build_asset_universe()
    asset_map, prices, ratings = _base_market(assets)
    client = build_clients(rng, num_clients=1)[0]
    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)
    state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)

    # Seed partial holdings
    for a in assets[:5]:
        dec = gate.evaluate_order(
            ProposedOrder(
                idempotency_key=f"seed-{a.asset_id}", day_index=0, trade_date="2025-01-01",
                client_id=client.client_id, asset_id=a.asset_id, side=OrderSide.BUY,
                proposed_qty=(client.initial_cash_inr * 0.1) / prices[a.asset_id], ref_price=prices[a.asset_id],
            ),
            client, state, prices, ratings,
        )
        if dec.approved_qty > 0:
            _apply_trade(state, a.asset_id, OrderSide.BUY, dec.approved_qty, prices[a.asset_id])

    for i in range(300):
        a = assets[int(rng.integers(0, len(assets)))]
        held = state.positions.get(a.asset_id, 0.0)
        qty = (held * float(rng.uniform(0.5, 50.0))) + float(rng.uniform(1.0, 5000.0))
        dec = gate.evaluate_order(
            ProposedOrder(
                idempotency_key=f"sell-{i}", day_index=1, trade_date="2025-01-02",
                client_id=client.client_id, asset_id=a.asset_id, side=OrderSide.SELL,
                proposed_qty=qty, ref_price=prices[a.asset_id],
            ),
            client, state, prices, ratings,
        )
        assert dec.approved_qty <= held + 1e-9
        if held <= 0.0:
            assert dec.status == DecisionStatus.REJECTED


def test_fuzz_200_boundary_buys_respect_cost_aware_cash_floor() -> None:
    """Buys sized right at naive (cash - min_cash*NAV) must still honor cash floor after 8 bps cost."""
    rng = np.random.default_rng(101)
    assets = build_asset_universe()
    asset_map, prices, ratings = _base_market(assets)
    clients = build_clients(rng, num_clients=20)
    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)
    liquid = next((a for a in assets if a.asset_class == AssetClass.LIQUID), assets[0])

    for i in range(200):
        client = clients[i % len(clients)]
        cash = float(rng.uniform(1e6, 5e7))
        state = PortfolioState(client_id=client.client_id, cash_inr=cash)
        naive_spend = cash * (1.0 - client.ips.min_cash_pct)
        dec = gate.evaluate_order(
            ProposedOrder(
                idempotency_key=f"cash-{i}", day_index=0, trade_date="2025-01-01",
                client_id=client.client_id, asset_id=liquid.asset_id, side=OrderSide.BUY,
                proposed_qty=naive_spend / prices[liquid.asset_id], ref_price=prices[liquid.asset_id],
            ),
            client, state, prices, ratings,
        )
        if dec.approved_qty > 0:
            _apply_trade(state, liquid.asset_id, OrderSide.BUY, dec.approved_qty, prices[liquid.asset_id])
        _assert_all_ips_invariants(client, state, asset_map, prices, ratings, f"cash-bound-{i}")


def test_fuzz_shared_issuer_stacking_never_exceeds_cap() -> None:
    """Buying multiple instruments from the same issuer sums exposure under max_single_issuer_pct."""
    rng = np.random.default_rng(303)
    assets = build_asset_universe()
    asset_map, prices, ratings = _base_market(assets)
    by_issuer: dict[str, list] = {}
    for a in assets:
        by_issuer.setdefault(a.issuer, []).append(a)
    shared = next((v for v in by_issuer.values() if len(v) >= 2), None)
    if not shared:
        pytest.skip("No shared issuer pair in universe")

    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)
    for client in build_clients(rng, num_clients=15):
        state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)
        for k, a in enumerate(shared):
            dec = gate.evaluate_order(
                ProposedOrder(
                    idempotency_key=f"iss-{client.client_id}-{k}", day_index=0, trade_date="2025-01-01",
                    client_id=client.client_id, asset_id=a.asset_id, side=OrderSide.BUY,
                    proposed_qty=(client.initial_cash_inr * 0.9) / prices[a.asset_id], ref_price=prices[a.asset_id],
                ),
                client, state, prices, ratings,
            )
            if dec.approved_qty > 0:
                _apply_trade(state, a.asset_id, OrderSide.BUY, dec.approved_qty, prices[a.asset_id])
        _assert_all_ips_invariants(client, state, asset_map, prices, ratings, f"shared-iss-{client.client_id}")


def test_fuzz_50_extreme_shocks_and_downgrades_auto_remediate() -> None:
    """50 randomized severe price surges/crashes + BB credit downgrades must all heal to 0 breaches."""
    rng = np.random.default_rng(909)
    assets = build_asset_universe()
    asset_map, base_prices, base_ratings = _base_market(assets)
    clients = build_clients(rng, num_clients=25)
    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)

    for trial in range(50):
        client = clients[trial % len(clients)]
        prices = dict(base_prices)
        ratings = dict(base_ratings)
        state = PortfolioState(client_id=client.client_id, cash_inr=client.initial_cash_inr)

        # Invest randomly into valid portfolio first
        order_ids = rng.permutation(len(assets))
        for j, idx in enumerate(order_ids[:8]):
            a = assets[int(idx)]
            dec = gate.evaluate_order(
                ProposedOrder(
                    idempotency_key=f"t{trial}-init-{j}", day_index=0, trade_date="2025-01-01",
                    client_id=client.client_id, asset_id=a.asset_id, side=OrderSide.BUY,
                    proposed_qty=(client.initial_cash_inr * float(rng.uniform(0.08, 0.25))) / prices[a.asset_id],
                    ref_price=prices[a.asset_id],
                ),
                client, state, prices, ratings,
            )
            if dec.approved_qty > 0:
                _apply_trade(state, a.asset_id, OrderSide.BUY, dec.approved_qty, prices[a.asset_id])

        # Apply severe random overnight price shock + bond credit downgrade
        for a in assets:
            if a.asset_class == AssetClass.EQUITY:
                prices[a.asset_id] *= float(rng.uniform(0.55, 1.75))
            elif a.is_bond:
                prices[a.asset_id] *= float(rng.uniform(0.75, 1.35))
        held_bonds = [aid for aid in list(state.positions) if asset_map[aid].is_bond]
        if held_bonds and rng.random() < 0.7:
            ratings[held_bonds[0]] = 1  # downgrade to BB

        # Run remediation loop
        for p_num in range(6):
            rems = gate.propose_passive_remediations(1, "2025-01-02", client, state, prices, ratings, pass_num=p_num)
            if not rems:
                break
            for r_ord in rems:
                dec = gate.evaluate_order(r_ord, client, state, prices, ratings)
                if dec.approved_qty > 0:
                    _apply_trade(state, r_ord.asset_id, r_ord.side, dec.approved_qty, prices[r_ord.asset_id])

        _assert_all_ips_invariants(client, state, asset_map, prices, ratings, f"shock-trial-{trial} {client.client_id}")