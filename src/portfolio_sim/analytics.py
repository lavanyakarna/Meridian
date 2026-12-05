"""Quantitative ablation, passive benchmarks, and live custom stress testing."""

from __future__ import annotations

import dataclasses
import json
import math
import pathlib
import sqlite3
import tempfile
from typing import Any
from unittest.mock import patch

import numpy as np

from portfolio_sim.agents import RegimeAgent
from portfolio_sim.engine import SimulationSummary, run_simulation
from portfolio_sim.models import AssetClass, MarketBar, RegimeLabel
from portfolio_sim.simulator import SimulatedUniverse, simulate_universe

TRADING_DAYS = 252
RISK_FREE_ANNUAL = 0.063
COST_RATE = 0.0008


def _compute_series_metrics(
    nav: np.ndarray,
    bench_nav: np.ndarray | None = None,
    rf_annual: float = RISK_FREE_ANNUAL,
) -> dict[str, float]:
    """Compute institutional risk-adjusted return metrics from a daily NAV curve."""
    nav = np.asarray(nav, dtype=float)
    n = len(nav)
    if n < 2 or nav[0] <= 0:
        return {
            "total_return_pct": 0.0,
            "cagr_pct": 0.0,
            "ann_vol_pct": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_dd_pct": 0.0,
            "info_ratio": 0.0,
        }

    total_ret = (nav[-1] / nav[0]) - 1.0
    years = max((n - 1) / TRADING_DAYS, 1e-6)
    cagr = (nav[-1] / nav[0]) ** (1.0 / years) - 1.0

    rets = np.diff(nav) / np.maximum(nav[:-1], 1e-9)
    rf_daily = (1.0 + rf_annual) ** (1.0 / TRADING_DAYS) - 1.0
    excess = rets - rf_daily

    std = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    ann_vol = std * math.sqrt(TRADING_DAYS)
    sharpe = (float(np.mean(excess)) / std * math.sqrt(TRADING_DAYS)) if std > 1e-12 else 0.0

    downside = np.minimum(excess, 0.0)
    down_dev = math.sqrt(float(np.mean(downside ** 2))) * math.sqrt(TRADING_DAYS)
    sortino = ((float(np.mean(excess)) * TRADING_DAYS) / down_dev) if down_dev > 1e-12 else 0.0

    peaks = np.maximum.accumulate(nav)
    dds = (nav / np.maximum(peaks, 1e-9)) - 1.0
    max_dd = float(np.min(dds))
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0

    info_ratio = 0.0
    if bench_nav is not None and len(bench_nav) == n:
        b_rets = np.diff(bench_nav) / np.maximum(bench_nav[:-1], 1e-9)
        active = rets - b_rets
        te = float(np.std(active, ddof=1)) * math.sqrt(TRADING_DAYS) if len(active) > 1 else 0.0
        if te > 1e-12:
            info_ratio = (float(np.mean(active)) * TRADING_DAYS) / te

    return {
        "total_return_pct": round(total_ret * 100.0, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "ann_vol_pct": round(ann_vol * 100.0, 2),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3),
        "calmar": round(calmar, 3),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "info_ratio": round(info_ratio, 3),
    }


def _load_fleet_nav(db_path: pathlib.Path) -> np.ndarray:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT SUM(nav_inr) FROM daily_nav GROUP BY day_index ORDER BY day_index ASC"
        ).fetchall()
    finally:
        conn.close()
    return np.array([float(r[0]) for r in rows], dtype=float)


def _passive_curve(uni: SimulatedUniverse, weights: np.ndarray, init_aum: float) -> np.ndarray:
    px = np.asarray(uni.prices_matrix, dtype=float)  # (n_days, n_assets)
    w = weights / max(float(weights.sum()), 1e-12)
    investable = init_aum * (1.0 - COST_RATE)
    shares = (investable * w) / np.maximum(px[0], 1e-9)
    return px @ shares


def _force_risk_on(orig_sig: Any) -> Any:
    """Return a copy of a RegimeSignal with regime locked to RISK_ON (causal ablation)."""
    for field_name in ("regime", "regime_label", "label"):
        if hasattr(orig_sig, field_name):
            updates = {field_name: RegimeLabel.RISK_ON}
            if hasattr(orig_sig, "confidence"):
                updates["confidence"] = 1.0
            if hasattr(orig_sig, "model_copy"):
                return orig_sig.model_copy(update=updates)
            if dataclasses.is_dataclass(orig_sig):
                return dataclasses.replace(orig_sig, **updates)
    return orig_sig


def run_quant_ablation(
    seed: int = 42,
    n_days: int = 504,
    num_clients: int = 50,
    json_out: str | pathlib.Path | None = "artifacts/ablation.json",
) -> dict[str, Any]:
    """Compare full Meridian vs Regime-Blind Ablation vs Passive 60/40 & Equal-Weight 1/N."""
    uni = simulate_universe(seed=seed, n_days=n_days, num_clients=num_clients, inject_shocks=True)
    init_aum = float(sum(c.initial_cash_inr for c in uni.clients))

    # Build passive benchmark weights
    n_assets = len(uni.assets)
    eq_mask = np.array([1.0 if a.asset_class == AssetClass.EQUITY else 0.0 for a in uni.assets])
    bd_mask = np.array([1.0 if a.is_bond else 0.0 for a in uni.assets])
    w_6040 = np.zeros(n_assets, dtype=float)
    if eq_mask.sum() > 0:
        w_6040 += 0.60 * (eq_mask / eq_mask.sum())
    if bd_mask.sum() > 0:
        w_6040 += 0.40 * (bd_mask / bd_mask.sum())
    w_eqwt = np.ones(n_assets, dtype=float) / max(n_assets, 1)

    nav_6040 = _passive_curve(uni, w_6040, init_aum)
    nav_1n = _passive_curve(uni, w_eqwt, init_aum)

    # Count how many clients' equity caps naive 60/40 violates on day 0
    naive_6040_breach_clients = sum(1 for c in uni.clients if 0.60 > c.ips.max_equity_pct + 1e-4)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)
        full_db = tmp_dir / "full.db"
        blind_db = tmp_dir / "blind.db"

        sum_full = run_simulation(full_db, seed=seed, n_days=n_days, num_clients=num_clients, universe=uni)
        nav_full = _load_fleet_nav(full_db)

        orig_predict = RegimeAgent.predict

        def _blind_predict(self: RegimeAgent, day_index: int, trade_date: str, prices_upto_t: np.ndarray) -> Any:
            return _force_risk_on(orig_predict(self, day_index, trade_date, prices_upto_t))

        with patch.object(RegimeAgent, "predict", _blind_predict):
            sum_blind = run_simulation(blind_db, seed=seed, n_days=n_days, num_clients=num_clients, universe=uni)
        nav_blind = _load_fleet_nav(blind_db)

    rows = [
        {
            "strategy": "Meridian (Full GMM + SLSQP + Gate)",
            **_compute_series_metrics(nav_full, bench_nav=nav_6040),
            "orders": sum_full.orders_total,
            "remediations": sum_full.remediation_orders,
            "ips_breaches": sum_full.sql_breach_rows,
            "wall_sec": round(sum_full.wall_time_sec, 2),
        },
        {
            "strategy": "Ablation: Regime-Blind (Static RISK_ON)",
            **_compute_series_metrics(nav_blind, bench_nav=nav_6040),
            "orders": sum_blind.orders_total,
            "remediations": sum_blind.remediation_orders,
            "ips_breaches": sum_blind.sql_breach_rows,
            "wall_sec": round(sum_blind.wall_time_sec, 2),
        },
        {
            "strategy": "Benchmark: Passive 60/40 (Unconstrained)",
            **_compute_series_metrics(nav_6040, bench_nav=nav_6040),
            "orders": n_assets * num_clients,
            "remediations": 0,
            "ips_breaches": naive_6040_breach_clients * n_days,
            "wall_sec": 0.0,
        },
        {
            "strategy": "Benchmark: Equal-Weight 1/N (Unconstrained)",
            **_compute_series_metrics(nav_1n, bench_nav=nav_6040),
            "orders": n_assets * num_clients,
            "remediations": 0,
            "ips_breaches": -1,  # unconstrained baseline
            "wall_sec": 0.0,
        },
    ]

    result = {
        "seed": seed,
        "n_days": n_days,
        "num_clients": num_clients,
        "risk_free_pct": RISK_FREE_ANNUAL * 100.0,
        "friction_bps": COST_RATE * 10000.0,
        "naive_6040_violated_clients": naive_6040_breach_clients,
        "gmm_delta": {
            "return_pp": round(rows[0]["total_return_pct"] - rows[1]["total_return_pct"], 2),
            "sharpe_delta": round(rows[0]["sharpe"] - rows[1]["sharpe"], 3),
            "sortino_delta": round(rows[0]["sortino"] - rows[1]["sortino"], 3),
            "max_dd_pp": round(rows[0]["max_dd_pct"] - rows[1]["max_dd_pct"], 2),
            "orders_delta": rows[0]["orders"] - rows[1]["orders"],
        },
        "strategies": rows,
    }

    if json_out:
        out_p = pathlib.Path(json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(result, indent=2), encoding="utf-8")

    return result


def inject_custom_shock(
    uni: SimulatedUniverse,
    shock_day: int = 250,
    equity_drop_pct: float = 25.0,
    bond_drop_pct: float = 8.0,
    downgrade_asset: str = "AUTO",
) -> tuple[SimulatedUniverse, str | None]:
    """Return a mutated copy of SimulatedUniverse containing an unseen adversarial shock."""
    sd = max(25, min(uni.n_days - 5, int(shock_day)))
    eq_mult = max(0.05, 1.0 - abs(equity_drop_pct) / 100.0)
    bd_base_drop = abs(bond_drop_pct) / 100.0

    # Pick bond to downgrade to BB
    dg_id: str | None = None
    if downgrade_asset and downgrade_asset.upper() != "NONE":
        target = downgrade_asset.strip().upper()
        if target == "AUTO":
            corp_bonds = [a for a in uni.assets if a.asset_class == AssetClass.CORP_BOND]
            if corp_bonds:
                dg_id = max(corp_bonds, key=lambda a: a.initial_rating_rank).asset_id
        else:
            for a in uni.assets:
                if a.asset_id.upper() == target or a.symbol.upper() == target:
                    dg_id = a.asset_id
                    break

    px = np.array(uni.prices_matrix, copy=True)
    for col, a in enumerate(uni.assets):
        if a.asset_class == AssetClass.EQUITY:
            px[sd:, col] *= eq_mult
        elif a.is_bond:
            dur_scale = min(1.8, max(0.35, a.duration_years / 5.0))
            b_mult = max(0.15, 1.0 - bd_base_drop * dur_scale)
            px[sd:, col] *= b_mult
        if dg_id and a.asset_id == dg_id:
            px[sd:, col] *= 0.88  # sudden 12% credit gap on downgrade

    ratings_by_day = [dict(r) for r in uni.ratings_by_day]
    if dg_id:
        for d in range(sd, uni.n_days):
            ratings_by_day[d][dg_id] = 1  # BB

    tag = f"CUSTOM_CRASH_EQ{int(abs(equity_drop_pct))}_BD{int(abs(bond_drop_pct))}"
    shock_tags = list(uni.shock_tags_by_day)
    shock_tags[sd] = tag

    col_of = {a.asset_id: i for i, a in enumerate(uni.assets)}
    bars_by_day: list[list[MarketBar]] = []
    for d, day_bars in enumerate(uni.bars_by_day):
        if d < sd:
            bars_by_day.append(list(day_bars))
            continue
        new_bars: list[MarketBar] = []
        for b in day_bars:
            upd: dict[str, Any] = {"close_price": float(px[d, col_of[b.asset_id]])}
            if dg_id and b.asset_id == dg_id:
                upd["rating_rank"] = 1
                upd["rating_label"] = "BB"
            if d == sd:
                upd["shock_tag"] = tag
            new_bars.append(b.model_copy(update=upd))
        bars_by_day.append(new_bars)

    stressed = dataclasses.replace(
        uni,
        prices_matrix=px,
        ratings_by_day=ratings_by_day,
        bars_by_day=bars_by_day,
        shock_tags_by_day=shock_tags,
    )
    return stressed, dg_id


def run_custom_stress(
    db_path: str | pathlib.Path = "artifacts/stress.db",
    seed: int = 42,
    n_days: int = 504,
    num_clients: int = 50,
    shock_day: int = 250,
    equity_drop_pct: float = 25.0,
    bond_drop_pct: float = 8.0,
    downgrade_asset: str = "AUTO",
) -> tuple[SimulationSummary, str | None]:
    """Run full simulation on an out-of-sample user-specified adversarial shock."""
    base_uni = simulate_universe(seed=seed, n_days=n_days, num_clients=num_clients, inject_shocks=True)
    stressed, dg_id = inject_custom_shock(
        base_uni,
        shock_day=shock_day,
        equity_drop_pct=equity_drop_pct,
        bond_drop_pct=bond_drop_pct,
        downgrade_asset=downgrade_asset,
    )
    summary = run_simulation(
        db_path=db_path,
        seed=seed,
        n_days=n_days,
        num_clients=num_clients,
        universe=stressed,
    )
    return summary, dg_id


def print_ablation_table(report: dict[str, Any]) -> None:
    print(f"\n=== MERIDIAN QUANT ABLATION & BENCHMARKS (seed={report['seed']}, {report['num_clients']} clients x {report['n_days']}d) ===")
    hdr = f"{'Strategy':44} {'Ret%':>7} {'CAGR%':>7} {'Vol%':>6} {'Sharpe':>7} {'Sortino':>8} {'Calmar':>7} {'MaxDD%':>7} {'IR':>6} {'Orders':>7} {'Breach':>7}"
    print(hdr)
    print("-" * len(hdr))
    for r in report["strategies"]:
        br = "N/A" if r["ips_breaches"] < 0 else str(r["ips_breaches"])
        print(
            f"{r['strategy']:44} "
            f"{r['total_return_pct']:+7.2f} "
            f"{r['cagr_pct']:+7.2f} "
            f"{r['ann_vol_pct']:6.2f} "
            f"{r['sharpe']:+7.3f} "
            f"{r['sortino']:+8.3f} "
            f"{r['calmar']:+7.3f} "
            f"{r['max_dd_pct']:7.2f} "
            f"{r['info_ratio']:+6.3f} "
            f"{r['orders']:7d} "
            f"{br:>7}"
        )
    gd = report["gmm_delta"]
    print(
        f"\nGMM Regime Value-Add vs Static: Ret {gd['return_pp']:+.2f} pp | "
        f"Sharpe {gd['sharpe_delta']:+.3f} | Sortino {gd['sortino_delta']:+.3f} | "
        f"MaxDD {gd['max_dd_pp']:+.2f} pp | Orders {gd['orders_delta']:+d}"
    )
    print(f"Naive 60/40 violates max_equity_pct on {report['naive_6040_violated_clients']}/{report['num_clients']} client accounts.")