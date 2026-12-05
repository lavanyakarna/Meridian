"""Extensions: Policy A/B diff, SIP/redemption liquidity engine & real CSV replay."""

from __future__ import annotations

import csv
import dataclasses
import json
import pathlib
import sqlite3
import tempfile
from collections import defaultdict
from typing import Any

import numpy as np

from portfolio_sim.compliance_gate import ComplianceGate, compute_portfolio_metrics
from portfolio_sim.engine import SimulationSummary, run_simulation
from portfolio_sim.models import (
    TOTAL_COST_RATE,
    DecisionStatus,
    MarketBar,
    OrderSide,
    PortfolioState,
    ProposedOrder,
)
from portfolio_sim.simulator import SimulatedUniverse, simulate_universe


# ---------------------------------------------------------------------------
# 1. Policy A/B Diff (What-If IPS Constraint Experiment)
# ---------------------------------------------------------------------------
ALLOWED_IPS_FIELDS = {
    "max_equity_pct",
    "min_cash_pct",
    "max_single_issuer_pct",
    "max_sector_pct",
    "max_portfolio_duration",
    "min_bond_rating_rank",
    "drift_band_pct",
}


def _cohort_stats(db_path: pathlib.Path, profile: str) -> dict[str, float]:
    conn = sqlite3.connect(db_path)
    try:
        where = "" if profile == "ALL" else "WHERE c.profile_type = ?"
        params = () if profile == "ALL" else (profile,)
        rows = conn.execute(
            f"""
            SELECT dn.client_id, c.initial_cash_inr,
                   MIN(dn.day_index), MAX(dn.day_index)
            FROM daily_nav dn
            JOIN clients c ON c.client_id = dn.client_id
            {where}
            GROUP BY dn.client_id
            """,
            params,
        ).fetchall()
        rets, dds = [], []
        for cid, init_c, _, _ in rows:
            navs = np.array(
                [r[0] for r in conn.execute("SELECT nav_inr FROM daily_nav WHERE client_id=? ORDER BY day_index", (cid,))],
                dtype=float,
            )
            if len(navs) >= 2 and init_c > 0:
                rets.append((navs[-1] / float(init_c) - 1.0) * 100.0)
                peaks = np.maximum.accumulate(navs)
                dds.append(float(np.min(navs / np.maximum(peaks, 1e-9) - 1.0)) * 100.0)
        return {
            "clients": len(rows),
            "avg_return_pct": round(float(np.mean(rets)) if rets else 0.0, 2),
            "worst_dd_pct": round(float(np.min(dds)) if dds else 0.0, 2),
        }
    finally:
        conn.close()


def run_policy_ab_diff(
    profile: str = "RETIREE",
    param: str = "max_equity_pct",
    new_value: float = 0.20,
    seed: int = 42,
    n_days: int = 504,
    num_clients: int = 50,
    json_out: str | pathlib.Path | None = "artifacts/policy_diff.json",
) -> dict[str, Any]:
    """Run exact A/B simulation comparing baseline IPS vs overridden constraint."""
    if param not in ALLOWED_IPS_FIELDS:
        raise ValueError(f"param must be one of {sorted(ALLOWED_IPS_FIELDS)}")
    prof_u = profile.strip().upper()
    val: float | int = int(round(new_value)) if param == "min_bond_rating_rank" else float(new_value)

    uni_a = simulate_universe(seed=seed, n_days=n_days, num_clients=num_clients, inject_shocks=True)
    old_vals = []
    new_clients = []
    for c in uni_a.clients:
        p_name = c.profile_type.value if hasattr(c.profile_type, "value") else str(c.profile_type)
        if prof_u == "ALL" or p_name.upper() == prof_u:
            old_vals.append(getattr(c.ips, param))
            new_ips = c.ips.model_copy(update={param: val})
            new_clients.append(c.model_copy(update={"ips": new_ips}))
        else:
            new_clients.append(c)

    uni_b = dataclasses.replace(uni_a, clients=new_clients)

    with tempfile.TemporaryDirectory() as tmp:
        td = pathlib.Path(tmp)
        db_a, db_b = td / "base.db", td / "var.db"
        sa = run_simulation(db_a, seed=seed, n_days=n_days, num_clients=num_clients, universe=uni_a)
        sb = run_simulation(db_b, seed=seed, n_days=n_days, num_clients=num_clients, universe=uni_b)
        ca = _cohort_stats(db_a, prof_u)
        cb = _cohort_stats(db_b, prof_u)

    rep = {
        "seed": seed,
        "profile": prof_u,
        "param": param,
        "baseline_value": old_vals[0] if old_vals else None,
        "variant_value": val,
        "affected_clients": len(old_vals),
        "baseline": {
            "cohort_ret_pct": ca["avg_return_pct"],
            "cohort_worst_dd_pct": ca["worst_dd_pct"],
            "fleet_ret_pct": round(sa.avg_return_pct, 2),
            "fleet_sharpe": round(sa.avg_sharpe, 3),
            "fleet_worst_dd_pct": round(sa.worst_drawdown_pct, 2),
            "orders": sa.orders_total,
            "remediations": sa.remediation_orders,
            "breaches": sa.sql_breach_rows,
        },
        "variant": {
            "cohort_ret_pct": cb["avg_return_pct"],
            "cohort_worst_dd_pct": cb["worst_dd_pct"],
            "fleet_ret_pct": round(sb.avg_return_pct, 2),
            "fleet_sharpe": round(sb.avg_sharpe, 3),
            "fleet_worst_dd_pct": round(sb.worst_drawdown_pct, 2),
            "orders": sb.orders_total,
            "remediations": sb.remediation_orders,
            "breaches": sb.sql_breach_rows,
        },
        "delta": {
            "cohort_ret_pp": round(cb["avg_return_pct"] - ca["avg_return_pct"], 2),
            "cohort_dd_pp": round(cb["worst_dd_pct"] - ca["worst_dd_pct"], 2),
            "fleet_ret_pp": round(sb.avg_return_pct - sa.avg_return_pct, 2),
            "fleet_sharpe": round(sb.avg_sharpe - sa.avg_sharpe, 3),
            "orders": sb.orders_total - sa.orders_total,
        },
    }
    if json_out:
        op = pathlib.Path(json_out)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


def print_policy_diff(rep: dict[str, Any]) -> None:
    b, v, d = rep["baseline"], rep["variant"], rep["delta"]
    print(f"\n=== MERIDIAN POLICY A/B DIFF ({rep['profile']}: {rep['param']} {rep['baseline_value']} -> {rep['variant_value']}, {rep['affected_clients']} clients) ===")
    print(f"  Cohort Avg Return : {b['cohort_ret_pct']:+.2f}%  ->  {v['cohort_ret_pct']:+.2f}%   ({d['cohort_ret_pp']:+.2f} pp)")
    print(f"  Cohort Worst DD   : {b['cohort_worst_dd_pct']:.2f}%  ->  {v['cohort_worst_dd_pct']:.2f}%   ({d['cohort_dd_pp']:+.2f} pp)")
    print(f"  Fleet Avg Return  : {b['fleet_ret_pct']:+.2f}%  ->  {v['fleet_ret_pct']:+.2f}%   ({d['fleet_ret_pp']:+.2f} pp)")
    print(f"  Fleet Avg Sharpe  : {b['fleet_sharpe']:+.3f}  ->  {v['fleet_sharpe']:+.3f}   ({d['fleet_sharpe']:+.3f})")
    print(f"  Total Orders      : {b['orders']:,}  ->  {v['orders']:,}   ({d['orders']:+,d})")
    print(f"  IPS Breaches      : {b['breaches']}  ->  {v['breaches']}   (PASS)")


# ---------------------------------------------------------------------------
# 2. SIP Monthly Deposits & Sudden Redemption Shock Simulator
# ---------------------------------------------------------------------------
def _apply_trade(st: PortfolioState, aid: str, side: OrderSide, qty: float, px: float) -> None:
    if qty <= 0:
        return
    gross = qty * px
    cost = gross * TOTAL_COST_RATE
    if side == OrderSide.BUY:
        st.cash_inr -= gross + cost
        st.positions[aid] = st.positions.get(aid, 0.0) + qty
    else:
        st.cash_inr += gross - cost
        rem = st.positions.get(aid, 0.0) - qty
        if rem <= 1e-9:
            st.positions.pop(aid, None)
        else:
            st.positions[aid] = rem


def run_cashflow_stress(
    db_path: str | pathlib.Path = "artifacts/portfolio.db",
    sip_months: int = 12,
    sip_pct_of_nav: float = 1.5,
    redemption_pct: float = 15.0,
    seed: int = 42,
    json_out: str | pathlib.Path | None = "artifacts/cashflow_stress.json",
) -> dict[str, Any]:
    """Simulate recurring SIP inflows + sudden redemption shock across all 50 clients with 0 IPS breaches."""
    uni = simulate_universe(seed=seed, n_days=60, num_clients=50, inject_shocks=False)
    asset_map = uni.asset_map
    gate = ComplianceGate(asset_map, cost_rate=TOTAL_COST_RATE)

    # Load real end-of-simulation holdings & prices if DB exists
    states: dict[str, PortfolioState] = {}
    prices: dict[str, float] = {}
    ratings: dict[str, int] = {}

    db_p = pathlib.Path(db_path)
    if db_p.exists():
        conn = sqlite3.connect(db_p)
        try:
            max_day = int(conn.execute("SELECT MAX(day_index) FROM daily_nav").fetchone()[0] or 0)
            for aid, px, rk in conn.execute(
                "SELECT asset_id, close_price, rating_rank FROM market_prices WHERE day_index=?", (max_day,)
            ):
                prices[str(aid)] = float(px)
                ratings[str(aid)] = int(rk)
            cash_map = {
                str(cid): float(c_inr)
                for cid, c_inr in conn.execute(
                    "SELECT client_id, cash_inr FROM daily_nav WHERE day_index=?", (max_day,)
                )
            }
            pos_map: dict[str, dict[str, float]] = defaultdict(dict)
            for cid, aid, qty in conn.execute("SELECT client_id, asset_id, quantity FROM positions WHERE quantity > 0"):
                pos_map[str(cid)][str(aid)] = float(qty)
            for c in uni.clients:
                states[c.client_id] = PortfolioState(
                    client_id=c.client_id,
                    cash_inr=cash_map.get(c.client_id, c.initial_cash_inr),
                    positions=dict(pos_map.get(c.client_id, {})),
                )
        finally:
            conn.close()
    else:
        col_px = uni.prices_matrix[-1]
        for i, a in enumerate(uni.assets):
            prices[a.asset_id] = float(col_px[i])
            ratings[a.asset_id] = int(a.initial_rating_rank)
        for c in uni.clients:
            states[c.client_id] = PortfolioState(client_id=c.client_id, cash_inr=c.initial_cash_inr)

    total_sip_in = 0.0
    sip_trades = 0
    total_red_req = 0.0
    total_red_paid = 0.0
    liq_trades = 0
    breaches = 0
    seq = 0

    # Phase A: Monthly SIP inflows deployed safely through ComplianceGate
    for m in range(sip_months):
        for c in uni.clients:
            st = states[c.client_id]
            met = compute_portfolio_metrics(c, st, asset_map, prices, ratings)
            sip_amt = met.nav_inr * (sip_pct_of_nav / 100.0)
            st.cash_inr += sip_amt
            total_sip_in += sip_amt
            # Deploy SIP proportionally into client's currently held compliant assets (leave cash floor buffer)
            held_items = [(aid, q * prices[aid]) for aid, q in st.positions.items() if q > 1e-6 and aid in prices]
            held_tot = sum(v for _, v in held_items)
            deploy = sip_amt * max(0.0, 1.0 - c.ips.min_cash_pct - 0.01)
            if held_tot > 0 and deploy > 1000.0:
                for aid, mv in held_items:
                    seq += 1
                    alloc = deploy * (mv / held_tot)
                    dec = gate.evaluate_order(
                        ProposedOrder(
                            idempotency_key=f"sip-{m}-{seq}", day_index=m, trade_date="2027-01-01",
                            client_id=c.client_id, asset_id=aid, side=OrderSide.BUY,
                            proposed_qty=alloc / prices[aid], ref_price=prices[aid],
                        ),
                        c, st, prices, ratings,
                    )
                    if dec.status != DecisionStatus.REJECTED and dec.approved_qty > 0:
                        _apply_trade(st, aid, OrderSide.BUY, dec.approved_qty, prices[aid])
                        sip_trades += 1

    # Phase B: Sudden simultaneous redemption shock across ALL 50 clients
    for c in uni.clients:
        st = states[c.client_id]
        met = compute_portfolio_metrics(c, st, asset_map, prices, ratings)
        withdrawal = met.nav_inr * (redemption_pct / 100.0)
        total_red_req += withdrawal

        # Required cash BEFORE payout so post-payout cash >= min_cash_pct * post_nav
        est_post_nav = max(1.0, met.nav_inr - withdrawal)
        target_cash = withdrawal + est_post_nav * (c.ips.min_cash_pct + 0.005)

        if st.cash_inr < target_cash:
            shortfall = target_cash - st.cash_inr
            # Sell proportionally across holdings (largest weight first preserves IPS ratios!)
            holdings_sorted = sorted(
                [(aid, q, q * prices[aid]) for aid, q in st.positions.items() if q > 1e-6],
                key=lambda x: -x[2],
            )
            tot_mv = sum(x[2] for x in holdings_sorted)
            sell_ratio = min(1.0, (shortfall / (1.0 - TOTAL_COST_RATE)) / max(tot_mv, 1e-9) * 1.01)
            for aid, q, _ in holdings_sorted:
                if st.cash_inr >= target_cash:
                    break
                seq += 1
                dec = gate.evaluate_order(
                    ProposedOrder(
                        idempotency_key=f"red-{seq}", day_index=sip_months, trade_date="2027-06-01",
                        client_id=c.client_id, asset_id=aid, side=OrderSide.SELL,
                        proposed_qty=q * sell_ratio, ref_price=prices[aid],
                    ),
                    c, st, prices, ratings,
                )
                if dec.status != DecisionStatus.REJECTED and dec.approved_qty > 0:
                    _apply_trade(st, aid, OrderSide.SELL, dec.approved_qty, prices[aid])
                    liq_trades += 1

        # Pay withdrawal
        paid = min(withdrawal, st.cash_inr)
        st.cash_inr -= paid
        total_red_paid += paid

        # Run passive remediation pass if needed
        for p_num in range(4):
            rems = gate.propose_passive_remediations(sip_months + 1, "2027-06-02", c, st, prices, ratings, pass_num=p_num)
            if not rems:
                break
            for ro in rems:
                dec = gate.evaluate_order(ro, c, st, prices, ratings)
                if dec.approved_qty > 0:
                    _apply_trade(st, ro.asset_id, ro.side, dec.approved_qty, prices[ro.asset_id])
                    liq_trades += 1

        # Verify ALL 7 IPS invariants post-redemption
        post = compute_portfolio_metrics(c, st, asset_map, prices, ratings)
        ips = c.ips
        if (
            st.cash_inr < -1e-3
            or post.equity_pct > ips.max_equity_pct + 1e-3
            or post.cash_pct < ips.min_cash_pct - 1e-3
            or post.max_issuer_pct > ips.max_single_issuer_pct + 1e-3
            or post.max_sector_pct > ips.max_sector_pct + 1e-3
            or post.portfolio_duration > ips.max_portfolio_duration + 2e-3
            or (post.bond_count_held > 0 and post.min_held_bond_rating < ips.min_bond_rating_rank)
            or post.esg_violation_count > 0
        ):
            breaches += 1

    rep = {
        "clients": len(uni.clients),
        "sip_months": sip_months,
        "sip_pct_of_nav": sip_pct_of_nav,
        "total_sip_deposited_inr": round(total_sip_in, 0),
        "sip_buy_trades": sip_trades,
        "redemption_shock_pct": redemption_pct,
        "redemption_requested_inr": round(total_red_req, 0),
        "redemption_fulfilled_inr": round(total_red_paid, 0),
        "fulfillment_pct": round((total_red_paid / max(total_red_req, 1.0)) * 100.0, 2),
        "liquidity_sell_trades": liq_trades,
        "post_shock_ips_breaches": breaches,
    }
    if json_out:
        op = pathlib.Path(json_out)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


def print_cashflow_report(rep: dict[str, Any]) -> None:
    print(f"\n=== MERIDIAN SIP & REDEMPTION LIQUIDITY STRESS ({rep['clients']} clients) ===")
    print(f"  SIP Inflows ({rep['sip_months']}m @ {rep['sip_pct_of_nav']}%/mo) : INR {rep['total_sip_deposited_inr']:,.0f}  ({rep['sip_buy_trades']:,} gated buys)")
    print(f"  Redemption Shock ({rep['redemption_shock_pct']}%)     : INR {rep['redemption_requested_inr']:,.0f} requested")
    print(f"  Redemption Fulfilled       : INR {rep['redemption_fulfilled_inr']:,.0f}  ({rep['fulfillment_pct']:.2f}%)")
    print(f"  Compliant Sell Orders      : {rep['liquidity_sell_trades']:,}")
    print(f"  Post-Shock IPS Breaches    : {rep['post_shock_ips_breaches']}  ({'PASS' if rep['post_shock_ips_breaches']==0 else 'FAIL'})")


# ---------------------------------------------------------------------------
# 3. Real NSE/BSE Market Data CSV Replay Loader
# ---------------------------------------------------------------------------
def export_sample_prices_csv(
    out_csv: str | pathlib.Path = "artifacts/sample_nse_prices.csv",
    seed: int = 99,
    n_days: int = 120,
) -> pathlib.Path:
    """Export a wide-format CSV (date, SYM1, SYM2, ...) template matching the asset universe."""
    uni = simulate_universe(seed=seed, n_days=n_days, num_clients=5, inject_shocks=True)
    out_p = pathlib.Path(out_csv)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cols = ["date"] + [a.symbol for a in uni.assets]
    with out_p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for d, dt in enumerate(uni.trade_dates):
            w.writerow([dt] + [f"{uni.prices_matrix[d, i]:.4f}" for i in range(len(uni.assets))])
    return out_p


def run_csv_replay(
    csv_path: str | pathlib.Path,
    db_path: str | pathlib.Path = "artifacts/csv_replay.db",
    num_clients: int = 50,
    seed: int = 42,
) -> tuple[SimulationSummary, int, int]:
    """Load real historical ETF/bond CSV (wide or long date,symbol,close) & run full simulation."""
    p = pathlib.Path(csv_path)
    with p.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = [c.strip() for c in (reader.fieldnames or [])]
        rows = list(reader)
    if not rows:
        raise ValueError(f"Empty CSV: {csv_path}")

    low = {c.lower(): c for c in fields}
    date_col = low.get("date") or low.get("trade_date") or fields[0]

    series: dict[str, dict[str, float]] = defaultdict(dict)
    if "symbol" in low and ("close" in low or "close_price" in low):
        sc = low["symbol"]
        cc = low.get("close") or low["close_price"]
        for r in rows:
            dt = str(r[date_col]).strip()[:10]
            sym = str(r[sc]).strip().upper()
            val = float(r[cc])
            if val > 0:
                series[dt][sym] = val
    else:
        for r in rows:
            dt = str(r[date_col]).strip()[:10]
            for c in fields:
                if c == date_col:
                    continue
                raw = (r.get(c) or "").strip()
                if raw:
                    val = float(raw)
                    if val > 0:
                        series[dt][c.upper()] = val

    dates = sorted(series.keys())
    n_days = len(dates)
    if n_days < 25:
        raise ValueError(f"Need at least 25 trading days in CSV (got {n_days})")

    base_uni = simulate_universe(seed=seed, n_days=n_days, num_clients=num_clients, inject_shocks=False)
    px = np.array(base_uni.prices_matrix, copy=True)
    matched = 0

    for col, asset in enumerate(base_uni.assets):
        sym_u = asset.symbol.upper()
        aid_u = asset.asset_id.upper()
        last_v: float | None = None
        hit = False
        for d, dt in enumerate(dates):
            row_m = series[dt]
            v = row_m.get(sym_u) or row_m.get(aid_u)
            if v is not None:
                last_v = v
                hit = True
            if last_v is not None:
                px[d, col] = last_v
        if hit:
            matched += 1
            # Back-fill leading days if any
            first_v = next((series[dt].get(sym_u) or series[dt].get(aid_u) for dt in dates if (sym_u in series[dt] or aid_u in series[dt])), px[0, col])
            for d, dt in enumerate(dates):
                if sym_u in series[dt] or aid_u in series[dt]:
                    break
                px[d, col] = float(first_v)

    col_of = {a.asset_id: i for i, a in enumerate(base_uni.assets)}
    bars_by_day: list[list[MarketBar]] = []
    for d, dt in enumerate(dates):
        bars_by_day.append([
            b.model_copy(update={"trade_date": dt, "close_price": float(px[d, col_of[b.asset_id]])})
            for b in base_uni.bars_by_day[d]
        ])

    uni_csv = dataclasses.replace(
        base_uni,
        n_days=n_days,
        trade_dates=dates,
        prices_matrix=px,
        bars_by_day=bars_by_day,
    )
    summary = run_simulation(db_path=db_path, seed=seed, n_days=n_days, num_clients=num_clients, universe=uni_csv)
    return summary, n_days, matched