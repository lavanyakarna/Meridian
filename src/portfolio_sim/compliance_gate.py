"""
Deterministic Pre-Trade Compliance Gate & Passive-Breach Remediation Engine.

Single source of truth for IPS enforcement. Every trade proposed by any agent
must pass `ComplianceGate.evaluate_order()` before entering the SQL ledger.

All upper bounds account explicitly for brokerage fee + slippage (`TOTAL_COST_RATE`)
shrinking post-trade NAV: N' = N - c * g.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from portfolio_sim.models import (
    TOTAL_COST_RATE,
    Asset,
    AssetClass,
    ClientAccount,
    DecisionStatus,
    GateDecision,
    OrderReason,
    OrderSide,
    PortfolioState,
    ProposedOrder,
)

# Rounding headroom for clipping so float division never overshoots a hard cap
_CLIP_SAFETY = 0.9995
_MIN_EXEC_QTY = 1e-6
_MIN_EXEC_NOTIONAL_INR = 1.0
_BREACH_EPS = 1e-5
_DUR_EPS = 1e-4


@dataclass(frozen=True)
class PortfolioMetrics:
    """Point-in-time compliance & valuation metrics for one client portfolio."""

    cash_inr: float
    holdings_value_inr: float
    nav_inr: float
    equity_value_inr: float
    equity_pct: float
    cash_pct: float
    issuer_values: dict[str, float]
    sector_values: dict[str, float]
    max_issuer_pct: float
    max_sector_pct: float
    min_held_bond_rating: int
    bond_count_held: int
    weighted_duration_inr: float
    portfolio_duration: float
    esg_violation_count: int


def compute_portfolio_metrics(
    client: ClientAccount,
    state: PortfolioState,
    asset_map: dict[str, Asset],
    prices: dict[str, float],
    live_ratings: dict[str, int],
) -> PortfolioMetrics:
    """Compute exact point-in-time valuation and IPS compliance indicators."""
    holdings_val = 0.0
    equity_val = 0.0
    issuer_vals: dict[str, float] = {}
    sector_vals: dict[str, float] = {}
    weighted_dur = 0.0
    bond_ratings: list[int] = []
    esg_violations = 0

    for aid, qty in state.positions.items():
        if qty <= _MIN_EXEC_QTY:
            continue
        asset = asset_map[aid]
        val = qty * prices[aid]
        holdings_val += val

        if asset.asset_class == AssetClass.EQUITY:
            equity_val += val

        issuer_vals[asset.issuer] = issuer_vals.get(asset.issuer, 0.0) + val
        sector_vals[asset.sector] = sector_vals.get(asset.sector, 0.0) + val
        weighted_dur += val * asset.duration_years

        if asset.is_bond:
            bond_ratings.append(live_ratings[aid])

        if client.esg_restricted and not asset.is_esg_eligible:
            esg_violations += 1

    nav = state.cash_inr + holdings_val
    inv_nav = (1.0 / nav) if nav > 0.0 else 0.0
    max_issuer_pct = (max(issuer_vals.values()) * inv_nav) if issuer_vals else 0.0
    max_sector_pct = (max(sector_vals.values()) * inv_nav) if sector_vals else 0.0

    return PortfolioMetrics(
        cash_inr=state.cash_inr,
        holdings_value_inr=holdings_val,
        nav_inr=nav,
        equity_value_inr=equity_val,
        equity_pct=equity_val * inv_nav,
        cash_pct=state.cash_inr * inv_nav,
        issuer_values=issuer_vals,
        sector_values=sector_vals,
        max_issuer_pct=max_issuer_pct,
        max_sector_pct=max_sector_pct,
        min_held_bond_rating=min(bond_ratings) if bond_ratings else 0,
        bond_count_held=len(bond_ratings),
        weighted_duration_inr=weighted_dur,
        portfolio_duration=weighted_dur * inv_nav,
        esg_violation_count=esg_violations,
    )


def find_ips_breaches(client: ClientAccount, metrics: PortfolioMetrics) -> list[str]:
    """Return list of violated IPS rule codes for a portfolio snapshot (empty = compliant)."""
    ips = client.ips
    breaches: list[str] = []

    if metrics.cash_inr < -1e-6:
        breaches.append("NEGATIVE_CASH")
    if metrics.equity_pct > ips.max_equity_pct + _BREACH_EPS:
        breaches.append("MAX_EQUITY_CAP")
    if metrics.cash_pct + _BREACH_EPS < ips.min_cash_pct:
        breaches.append("MIN_CASH_BUFFER")
    if metrics.max_issuer_pct > ips.max_single_issuer_pct + _BREACH_EPS:
        breaches.append("MAX_SINGLE_ISSUER")
    if metrics.max_sector_pct > ips.max_sector_pct + _BREACH_EPS:
        breaches.append("MAX_SECTOR_CAP")
    if metrics.bond_count_held > 0 and metrics.min_held_bond_rating < ips.min_bond_rating_rank:
        breaches.append("BOND_RATING_FLOOR")
    if metrics.portfolio_duration > ips.max_portfolio_duration + _DUR_EPS:
        breaches.append("MAX_DURATION_CAP")
    if metrics.esg_violation_count > 0:
        breaches.append("ESG_EXCLUSION")

    return breaches


class ComplianceGate:
    """Stateless, deterministic pre-trade IPS compliance verifier."""

    def __init__(self, asset_map: dict[str, Asset], cost_rate: float = TOTAL_COST_RATE) -> None:
        self.asset_map = asset_map
        self.cost_rate = cost_rate

    def evaluate_order(
        self,
        order: ProposedOrder,
        client: ClientAccount,
        state: PortfolioState,
        prices: dict[str, float],
        live_ratings: dict[str, int],
    ) -> GateDecision:
        """
        Inspect a single ProposedOrder against `client.ips` and `state`.
        Returns APPROVED, CLIPPED (trimmed to max compliant qty), or REJECTED.
        """
        # 1. Malformed / adversarial input guards (NaN, inf, non-positive)
        if not math.isfinite(order.proposed_qty) or order.proposed_qty <= _MIN_EXEC_QTY:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=["INVALID_QTY"],
                detail=f"Rejected non-finite or non-positive quantity: {order.proposed_qty}",
            )

        if order.asset_id not in self.asset_map or order.asset_id not in prices:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=["UNKNOWN_ASSET"],
                detail=f"Asset '{order.asset_id}' not in approved investable universe",
            )

        price = prices[order.asset_id]
        if (
            not math.isfinite(order.ref_price)
            or order.ref_price <= 0.0
            or not math.isfinite(price)
            or price <= 0.0
        ):
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=["INVALID_PRICE"],
                detail=f"Rejected invalid price (ref={order.ref_price}, market={price})",
            )

        asset = self.asset_map[order.asset_id]
        ips = client.ips
        c = self.cost_rate

        # 2. SELL path: strictly enforce no short selling
        if order.side == OrderSide.SELL:
            held = state.positions.get(order.asset_id, 0.0)
            if held <= _MIN_EXEC_QTY:
                return GateDecision(
                    order=order,
                    status=DecisionStatus.REJECTED,
                    approved_qty=0.0,
                    rule_codes=["NO_SHORT_SELLING"],
                    detail=f"Cannot sell {order.asset_id}: zero position held",
                )
            if order.proposed_qty > held + 1e-9:
                clipped_qty = round(held, 6)
                return GateDecision(
                    order=order,
                    status=DecisionStatus.CLIPPED,
                    approved_qty=clipped_qty,
                    rule_codes=["NO_SHORT_SELLING"],
                    detail=f"Clipped SELL from {order.proposed_qty:.4f} to held qty {clipped_qty:.4f}",
                )
            return GateDecision(
                order=order,
                status=DecisionStatus.APPROVED,
                approved_qty=round(order.proposed_qty, 6),
                rule_codes=["OK"],
                detail="SELL approved within held position",
            )

        # 3. BUY path: hard categorical eligibility checks first
        hard_blocks: list[str] = []
        if client.esg_restricted and not asset.is_esg_eligible:
            hard_blocks.append("ESG_EXCLUSION")
        if asset.asset_class == AssetClass.EQUITY and ips.max_equity_pct <= 0.0:
            hard_blocks.append("ZERO_EQUITY_MANDATE")
        if asset.is_bond and live_ratings[asset.asset_id] < ips.min_bond_rating_rank:
            hard_blocks.append("BOND_RATING_FLOOR")

        if hard_blocks:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=hard_blocks,
                detail=f"Hard IPS exclusion blocked BUY of {order.asset_id}: {','.join(hard_blocks)}",
            )

        # 4. BUY path: continuous fee-adjusted upper bounds on gross notional g = qty * price
        m = compute_portfolio_metrics(client, state, self.asset_map, prices, live_ratings)
        nav = m.nav_inr
        if nav <= 0.0:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=["ZERO_NAV"],
                detail="Account NAV is non-positive",
            )

        proposed_g = order.proposed_qty * price
        max_g = proposed_g
        binding_rules: list[str] = []

        def tighten(limit_g: float, code: str) -> None:
            nonlocal max_g
            safe_limit = max(0.0, limit_g * _CLIP_SAFETY)
            if safe_limit + 1e-6 < proposed_g:
                if safe_limit < max_g:
                    max_g = safe_limit
                if code not in binding_rules:
                    binding_rules.append(code)

        # (a) Cash sufficiency: cash - g*(1+c) >= 0
        tighten(m.cash_inr / (1.0 + c), "INSUFFICIENT_CASH")

        # (b) Min cash buffer: (cash - g*(1+c)) / (N - c*g) >= min_cash_pct
        mc = ips.min_cash_pct
        tighten((m.cash_inr - mc * nav) / (1.0 + c * (1.0 - mc)), "MIN_CASH_BUFFER")

        # (c) Equity ceiling: (eq_val + g) / (N - c*g) <= max_equity_pct
        if asset.asset_class == AssetClass.EQUITY:
            cap = ips.max_equity_pct
            tighten((cap * nav - m.equity_value_inr) / (1.0 + cap * c), "MAX_EQUITY_CAP")

        # (d) Single-issuer concentration: (issuer_val + g) / (N - c*g) <= max_single_issuer_pct
        iss_cap = ips.max_single_issuer_pct
        iss_val = m.issuer_values.get(asset.issuer, 0.0)
        tighten((iss_cap * nav - iss_val) / (1.0 + iss_cap * c), "MAX_SINGLE_ISSUER")

        # (e) Sector concentration: (sector_val + g) / (N - c*g) <= max_sector_pct
        sec_cap = ips.max_sector_pct
        sec_val = m.sector_values.get(asset.sector, 0.0)
        tighten((sec_cap * nav - sec_val) / (1.0 + sec_cap * c), "MAX_SECTOR_CAP")

        # (f) Portfolio duration ceiling: (W_D + g*d_a) / (N - c*g) <= max_portfolio_duration
        d_cap = ips.max_portfolio_duration
        d_a = asset.duration_years
        denom_d = d_a + d_cap * c
        if denom_d > 0.0 and d_a > 0.0:
            tighten((d_cap * nav - m.weighted_duration_inr) / denom_d, "MAX_DURATION_CAP")

        # Guard: ensure the fee shrinkage doesn't push an *unrelated* asset over its cap
        max_other_ratio = 0.0
        for iss, val in m.issuer_values.items():
            if iss != asset.issuer and ips.max_single_issuer_pct > 0:
                max_other_ratio = max(max_other_ratio, val / ips.max_single_issuer_pct)
        for sec, val in m.sector_values.items():
            if sec != asset.sector and ips.max_sector_pct > 0:
                max_other_ratio = max(max_other_ratio, val / ips.max_sector_pct)
        if asset.asset_class != AssetClass.EQUITY and ips.max_equity_pct > 0 and m.equity_value_inr > 0:
            max_other_ratio = max(max_other_ratio, m.equity_value_inr / ips.max_equity_pct)
        if c > 0.0 and max_other_ratio > 0.0:
            denom_headroom_g = (nav - max_other_ratio) / c
            if denom_headroom_g < proposed_g:
                tighten(denom_headroom_g, "FEE_DENOM_HEADROOM")

        if max_g < _MIN_EXEC_NOTIONAL_INR:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=binding_rules or ["IPS_LIMIT_REACHED"],
                detail=f"Zero compliant headroom to BUY {order.asset_id} ({','.join(binding_rules)})",
            )

        approved_qty = math.floor((max_g / price) * 1_000_000.0) / 1_000_000.0
        if approved_qty <= _MIN_EXEC_QTY:
            return GateDecision(
                order=order,
                status=DecisionStatus.REJECTED,
                approved_qty=0.0,
                rule_codes=binding_rules or ["IPS_LIMIT_REACHED"],
                detail=f"Clipped BUY quantity below precision floor for {order.asset_id}",
            )

        if binding_rules and approved_qty + 1e-6 < order.proposed_qty:
            return GateDecision(
                order=order,
                status=DecisionStatus.CLIPPED,
                approved_qty=approved_qty,
                rule_codes=binding_rules,
                detail=(
                    f"Clipped BUY {order.asset_id}: {order.proposed_qty:.4f} -> {approved_qty:.4f} "
                    f"by {','.join(binding_rules)}"
                ),
            )

        return GateDecision(
            order=order,
            status=DecisionStatus.APPROVED,
            approved_qty=round(order.proposed_qty, 6),
            rule_codes=["OK"],
            detail="BUY approved within all IPS limits",
        )

    def propose_passive_remediations(
        self,
        day_index: int,
        trade_date: str,
        client: ClientAccount,
        state: PortfolioState,
        prices: dict[str, float],
        live_ratings: dict[str, int],
        pass_num: int = 0,
    ) -> list[ProposedOrder]:
        """
        Detect passive IPS breaches (caused by price moves, rate shocks, or credit
        downgrades) and generate compliant SELL-down remediation orders.
        """
        ips = client.ips
        c = self.cost_rate
        sim_state = state.copy()
        sell_qty_map: dict[str, float] = {}

        def queue_sell(aid: str, qty: float) -> None:
            held = sim_state.positions.get(aid, 0.0)
            q = min(held, max(0.0, qty))
            if q <= _MIN_EXEC_QTY:
                return
            g = q * prices[aid]
            sim_state.positions[aid] = held - q
            if sim_state.positions[aid] <= _MIN_EXEC_QTY:
                sim_state.positions.pop(aid, None)
            sim_state.cash_inr += g * (1.0 - c)
            sell_qty_map[aid] = sell_qty_map.get(aid, 0.0) + q

        # 1. Full liquidation of ineligible holdings (downgraded bond / ESG breach / zero-equity)
        for aid, qty in list(sim_state.positions.items()):
            if qty <= _MIN_EXEC_QTY:
                continue
            asset = self.asset_map[aid]
            ineligible = (
                (asset.is_bond and live_ratings[aid] < ips.min_bond_rating_rank)
                or (client.esg_restricted and not asset.is_esg_eligible)
                or (asset.asset_class == AssetClass.EQUITY and ips.max_equity_pct <= 0.0)
            )
            if ineligible:
                queue_sell(aid, qty)

        # 2. Iterative trim of continuous ratio caps (buffer = 0.992 prevents fee-induced flicker)
        for _ in range(6):
            m = compute_portfolio_metrics(client, sim_state, self.asset_map, prices, live_ratings)
            nav = m.nav_inr
            if nav <= 0.0:
                break
            changed = False

            # (a) Excess equity
            if m.equity_pct > ips.max_equity_pct + _BREACH_EPS:
                tgt = ips.max_equity_pct * 0.990
                need_g = (m.equity_value_inr - tgt * nav) / max(1e-6, 1.0 - tgt * c)
                eq_holdings = sorted(
                    [
                        (aid, q * prices[aid])
                        for aid, q in sim_state.positions.items()
                        if self.asset_map[aid].asset_class == AssetClass.EQUITY and q > _MIN_EXEC_QTY
                    ],
                    key=lambda x: x[1],
                    reverse=True,
                )
                for aid, val in eq_holdings:
                    if need_g <= 1.0:
                        break
                    trim_g = min(val, need_g)
                    queue_sell(aid, trim_g / prices[aid])
                    need_g -= trim_g
                    changed = True

            # (b) Excess single issuer
            m = compute_portfolio_metrics(client, sim_state, self.asset_map, prices, live_ratings)
            nav = m.nav_inr
            for iss, val in sorted(m.issuer_values.items(), key=lambda x: x[1], reverse=True):
                if val / nav > ips.max_single_issuer_pct + _BREACH_EPS:
                    tgt = ips.max_single_issuer_pct * 0.990
                    need_g = (val - tgt * nav) / max(1e-6, 1.0 - tgt * c)
                    iss_assets = sorted(
                        [
                            (aid, q * prices[aid])
                            for aid, q in sim_state.positions.items()
                            if self.asset_map[aid].issuer == iss and q > _MIN_EXEC_QTY
                        ],
                        key=lambda x: x[1],
                        reverse=True,
                    )
                    for aid, aval in iss_assets:
                        if need_g <= 1.0:
                            break
                        trim_g = min(aval, need_g)
                        queue_sell(aid, trim_g / prices[aid])
                        need_g -= trim_g
                        changed = True

            # (c) Excess sector
            m = compute_portfolio_metrics(client, sim_state, self.asset_map, prices, live_ratings)
            nav = m.nav_inr
            for sec, val in sorted(m.sector_values.items(), key=lambda x: x[1], reverse=True):
                if val / nav > ips.max_sector_pct + _BREACH_EPS:
                    tgt = ips.max_sector_pct * 0.990
                    need_g = (val - tgt * nav) / max(1e-6, 1.0 - tgt * c)
                    sec_assets = sorted(
                        [
                            (aid, q * prices[aid])
                            for aid, q in sim_state.positions.items()
                            if self.asset_map[aid].sector == sec and q > _MIN_EXEC_QTY
                        ],
                        key=lambda x: x[1],
                        reverse=True,
                    )
                    for aid, aval in sec_assets:
                        if need_g <= 1.0:
                            break
                        trim_g = min(aval, need_g)
                        queue_sell(aid, trim_g / prices[aid])
                        need_g -= trim_g
                        changed = True

            # (d) Excess portfolio duration
            m = compute_portfolio_metrics(client, sim_state, self.asset_map, prices, live_ratings)
            nav = m.nav_inr
            if m.portfolio_duration > ips.max_portfolio_duration + _DUR_EPS:
                tgt_d = ips.max_portfolio_duration * 0.985
                excess_wd = m.weighted_duration_inr - tgt_d * nav
                dur_assets = sorted(
                    [
                        (aid, self.asset_map[aid].duration_years, q * prices[aid])
                        for aid, q in sim_state.positions.items()
                        if self.asset_map[aid].duration_years > 0.0 and q > _MIN_EXEC_QTY
                    ],
                    key=lambda x: x[1],
                    reverse=True,
                )
                for aid, dur, aval in dur_assets:
                    if excess_wd <= 1.0:
                        break
                    eff_dur = max(1e-4, dur - tgt_d * c)
                    trim_g = min(aval, excess_wd / eff_dur)
                    queue_sell(aid, trim_g / prices[aid])
                    excess_wd -= trim_g * eff_dur
                    changed = True

            # (e) Below minimum cash buffer
            m = compute_portfolio_metrics(client, sim_state, self.asset_map, prices, live_ratings)
            nav = m.nav_inr
            if m.cash_pct + _BREACH_EPS < ips.min_cash_pct:
                tgt_c = min(0.95, ips.min_cash_pct + 0.005)
                need_g = (tgt_c * nav - m.cash_inr) / max(1e-6, 1.0 - c * (1.0 - tgt_c))
                all_holdings = sorted(
                    [(aid, q * prices[aid]) for aid, q in sim_state.positions.items() if q > _MIN_EXEC_QTY],
                    key=lambda x: x[1],
                    reverse=True,
                )
                for aid, aval in all_holdings:
                    if need_g <= 1.0:
                        break
                    trim_g = min(aval, need_g)
                    queue_sell(aid, trim_g / prices[aid])
                    need_g -= trim_g
                    changed = True

            if not changed:
                break

        orders: list[ProposedOrder] = []
        for aid in sorted(sell_qty_map.keys()):
            qty = min(state.positions.get(aid, 0.0), sell_qty_map[aid])
            if qty > _MIN_EXEC_QTY:
                orders.append(
                    ProposedOrder(
                        idempotency_key=f"d{day_index:04d}:{client.client_id}:REMED_P{pass_num}:SELL:{aid}",
                        day_index=day_index,
                        trade_date=trade_date,
                        client_id=client.client_id,
                        asset_id=aid,
                        side=OrderSide.SELL,
                        proposed_qty=round(qty, 6),
                        ref_price=prices[aid],
                        reason_tag=OrderReason.PASSIVE_REMEDIATION,
                    )
                )
        return orders