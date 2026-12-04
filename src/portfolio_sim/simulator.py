"""Deterministic seeded simulator for 20 assets, 50 diverse clients, and 504 trading days."""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

import numpy as np

from portfolio_sim.models import (
    RANK_TO_RATING,
    RATING_TO_RANK,
    Asset,
    AssetClass,
    ClientAccount,
    IPSConstraints,
    MarketBar,
    ProfileType,
)

DEFAULT_TRADING_DAYS = 504  # 2 years x 252 trading days/year
DEFAULT_NUM_CLIENTS = 50
DOWNGRADE_ASSET_ID = "CB-AA-LNTF"
DOWNGRADE_DAY_INDEX = 285


@dataclass(frozen=True)
class SimulatedUniverse:
    """Complete seeded market dataset passed into the simulation engine."""

    seed: int
    n_days: int
    trade_dates: list[str]
    assets: list[Asset]
    asset_map: dict[str, Asset]
    clients: list[ClientAccount]
    bars_by_day: list[list[MarketBar]]
    prices_matrix: np.ndarray        # Shape: (n_days, n_assets), float64
    ratings_by_day: list[dict[str, int]]
    shock_tags_by_day: list[str | None]


def build_asset_universe() -> list[Asset]:
    """Build 20 realistic Indian multi-asset instruments (including corporate debt & non-ESG names)."""
    specs = [
        # --- Government & State Development Loans (SOV, rank 6) ---
        ("SDL-KA-3Y", "SDLKA3Y", "Karnataka SDL 3Y Bond", AssetClass.GOVT_BOND,
         "STATE_KARNATAKA", "SOVEREIGN_SDL", "SOV", 2.6, True, 8.0),
        ("GSEC-5Y", "GSEC5Y", "GOI G-Sec 5Y Benchmark", AssetClass.GOVT_BOND,
         "GOVT_OF_INDIA", "SOVEREIGN", "SOV", 4.3, True, 6.0),
        ("GSEC-10Y", "GSEC10Y", "GOI G-Sec 10Y Benchmark", AssetClass.GOVT_BOND,
         "GOVT_OF_INDIA", "SOVEREIGN", "SOV", 7.6, True, 6.0),

        # --- Corporate Bonds (AAA / AA / A / BBB) ---
        ("CB-AAA-REC", "RECBOND", "REC Ltd AAA 2029 NCD", AssetClass.CORP_BOND,
         "REC_LTD", "POWER_INFRA", "AAA", 2.8, True, 18.0),
        ("CB-AAA-PFC", "PFCBOND", "PFC Ltd AAA 2028 NCD", AssetClass.CORP_BOND,
         "PFC_LTD", "POWER_INFRA", "AAA", 2.1, True, 18.0),
        ("CB-AAA-HDFC", "HDFCBOND", "HDFC Bank AAA Infra Bond", AssetClass.CORP_BOND,
         "HDFC_BANK", "BANKING", "AAA", 3.2, True, 16.0),
        ("CB-AA-TATA", "TATABOND", "Tata Capital AA Senior NCD", AssetClass.CORP_BOND,
         "TATA_CAPITAL", "NBFC", "AA", 3.5, True, 24.0),
        ("CB-AA-LNTF", "LNTFBOND", "Apex Credit AA Corporate NCD", AssetClass.CORP_BOND,
         "APEX_CREDIT", "NBFC", "AA", 4.0, True, 26.0),
        ("CB-A-INDUS", "INDUSBOND", "Indus Roads A Rated Bond", AssetClass.CORP_BOND,
         "INDUS_INFRA", "INFRASTRUCTURE", "A", 3.0, True, 35.0),
        ("CB-BBB-COAL", "COALBOND", "Thermal Coal Fin BBB NCD", AssetClass.CORP_BOND,
         "THERMAL_COAL_FIN", "FOSSIL_ENERGY", "BBB", 2.6, False, 45.0),

        # --- Liquid / Money Market ---
        ("LIQ-TBILL", "TBILL91", "91-Day T-Bill Liquid ETF", AssetClass.LIQUID,
         "RBI_TBILL", "MONEY_MARKET", "N/A", 0.20, True, 10.0),
        ("LIQ-TREPS", "LIQBEES", "Overnight TREPS Liquid ETF", AssetClass.LIQUID,
         "CCIL_TREPS", "MONEY_MARKET", "N/A", 0.05, True, 10.0),

        # --- Gold ---
        ("GLD-ETF", "GOLDBEES", "Domestic Gold ETF", AssetClass.GOLD,
         "SOV_GOLD_TRUST", "PRECIOUS_METALS", "N/A", 0.0, True, 30.0),
        ("GLD-SGB", "SGBPROXY", "Gold Bullion Notes ETF", AssetClass.GOLD,
         "BULLION_CUSTODY", "PRECIOUS_METALS", "N/A", 0.0, True, 25.0),

        # --- Equities (6 sectors; 2 non-ESG) ---
        ("EQ-IT", "ITBEES", "Nifty IT Sector ETF", AssetClass.EQUITY,
         "NIFTY_IT_INDEX", "TECHNOLOGY", "N/A", 0.0, True, 22.0),
        ("EQ-BANK", "BANKBEES", "Nifty Bank Sector ETF", AssetClass.EQUITY,
         "NIFTY_BANK_INDEX", "BANKING", "N/A", 0.0, True, 19.0),
        ("EQ-PHARMA", "PHARMABEES", "Healthcare & Pharma ETF", AssetClass.EQUITY,
         "NIFTY_PHARMA_IDX", "HEALTHCARE", "N/A", 0.0, True, 24.0),
        ("EQ-GREEN", "GREENPWR", "India Renewables Equity ETF", AssetClass.EQUITY,
         "SOLAR_WIND_CORP", "RENEWABLES", "N/A", 0.0, True, 28.0),
        ("EQ-ENERGY", "OILGASETF", "Oil & Gas Exploration ETF", AssetClass.EQUITY,
         "FOSSIL_ENERGY_IDX", "FOSSIL_ENERGY", "N/A", 0.0, False, 20.0),
        ("EQ-TOBACCO", "TOBFMCG", "Tobacco & Consumer Staples", AssetClass.EQUITY,
         "HERITAGE_TOBACCO", "TOBACCO_FMCG", "N/A", 0.0, False, 20.0),
    ]

    return [
        Asset(
            asset_id=aid,
            symbol=sym,
            asset_name=name,
            asset_class=aclass,
            issuer=issuer,
            sector=sector,
            initial_rating=rating,
            initial_rating_rank=RATING_TO_RANK[rating],
            duration_years=dur,
            is_esg_eligible=esg,
            annual_fee_bps=fee,
        )
        for aid, sym, name, aclass, issuer, sector, rating, dur, esg, fee in specs
    ]


def build_clients(rng: np.random.Generator, num_clients: int = DEFAULT_NUM_CLIENTS) -> list[ClientAccount]:
    """Generate `num_clients` distinct accounts evenly split across 5 investor profiles."""
    profiles = [
        ProfileType.RETIREE,
        ProfileType.BALANCED,
        ProfileType.GROWTH_HNI,
        ProfileType.TREASURY,
        ProfileType.ESG_CORE,
    ]
    clients: list[ClientAccount] = []

    for i in range(num_clients):
        profile = profiles[i % len(profiles)]
        cid = f"CLT-{i + 1:03d}"

        if profile == ProfileType.RETIREE:
            risk_tier = int(rng.choice([1, 2]))
            initial_cash = round(float(rng.uniform(2_500_000, 8_000_000)), 2)
            horizon = int(rng.integers(4, 10))
            esg = False
            ips = IPSConstraints(
                client_id=cid,
                max_equity_pct=round(float(rng.uniform(0.14, 0.22)), 3),
                min_cash_pct=round(float(rng.uniform(0.10, 0.14)), 3),
                max_single_issuer_pct=round(float(rng.uniform(0.15, 0.18)), 3),
                max_sector_pct=round(float(rng.uniform(0.26, 0.32)), 3),
                min_bond_rating_rank=RATING_TO_RANK["AA"],
                max_portfolio_duration=round(float(rng.uniform(3.4, 4.4)), 2),
                drift_band_pct=round(float(rng.uniform(0.030, 0.042)), 3),
                min_trade_inr=5_000.0,
            )
        elif profile == ProfileType.BALANCED:
            risk_tier = 3
            initial_cash = round(float(rng.uniform(4_000_000, 15_000_000)), 2)
            horizon = int(rng.integers(7, 15))
            esg = False
            ips = IPSConstraints(
                client_id=cid,
                max_equity_pct=round(float(rng.uniform(0.42, 0.52)), 3),
                min_cash_pct=round(float(rng.uniform(0.06, 0.10)), 3),
                max_single_issuer_pct=round(float(rng.uniform(0.15, 0.19)), 3),
                max_sector_pct=round(float(rng.uniform(0.28, 0.34)), 3),
                min_bond_rating_rank=RATING_TO_RANK["A"],
                max_portfolio_duration=round(float(rng.uniform(4.4, 5.4)), 2),
                drift_band_pct=round(float(rng.uniform(0.030, 0.045)), 3),
                min_trade_inr=7_500.0,
            )
        elif profile == ProfileType.GROWTH_HNI:
            risk_tier = int(rng.choice([4, 5]))
            initial_cash = round(float(rng.uniform(10_000_000, 50_000_000)), 2)
            horizon = int(rng.integers(10, 20))
            esg = False
            ips = IPSConstraints(
                client_id=cid,
                max_equity_pct=round(float(rng.uniform(0.65, 0.75)), 3),
                min_cash_pct=round(float(rng.uniform(0.04, 0.07)), 3),
                max_single_issuer_pct=round(float(rng.uniform(0.17, 0.22)), 3),
                max_sector_pct=round(float(rng.uniform(0.30, 0.38)), 3),
                min_bond_rating_rank=RATING_TO_RANK["BBB"],
                max_portfolio_duration=round(float(rng.uniform(5.2, 6.6)), 2),
                drift_band_pct=round(float(rng.uniform(0.035, 0.050)), 3),
                min_trade_inr=10_000.0,
            )
        elif profile == ProfileType.TREASURY:
            risk_tier = 1
            initial_cash = round(float(rng.uniform(15_000_000, 45_000_000)), 2)
            horizon = int(rng.integers(1, 4))
            esg = False
            ips = IPSConstraints(
                client_id=cid,
                max_equity_pct=0.0,  # Hard zero-equity corporate treasury mandate
                min_cash_pct=round(float(rng.uniform(0.16, 0.22)), 3),
                max_single_issuer_pct=round(float(rng.uniform(0.16, 0.20)), 3),
                max_sector_pct=round(float(rng.uniform(0.28, 0.35)), 3),
                min_bond_rating_rank=RATING_TO_RANK["AAA"],
                max_portfolio_duration=round(float(rng.uniform(2.5, 3.3)), 2),
                drift_band_pct=round(float(rng.uniform(0.025, 0.038)), 3),
                min_trade_inr=15_000.0,
            )
        else:  # ProfileType.ESG_CORE
            risk_tier = int(rng.choice([2, 3]))
            initial_cash = round(float(rng.uniform(3_500_000, 12_000_000)), 2)
            horizon = int(rng.integers(6, 15))
            esg = True
            ips = IPSConstraints(
                client_id=cid,
                max_equity_pct=round(float(rng.uniform(0.36, 0.46)), 3),
                min_cash_pct=round(float(rng.uniform(0.07, 0.11)), 3),
                max_single_issuer_pct=round(float(rng.uniform(0.15, 0.19)), 3),
                max_sector_pct=round(float(rng.uniform(0.26, 0.33)), 3),
                min_bond_rating_rank=RATING_TO_RANK["A"],
                max_portfolio_duration=round(float(rng.uniform(4.0, 5.2)), 2),
                drift_band_pct=round(float(rng.uniform(0.030, 0.045)), 3),
                min_trade_inr=6_000.0,
            )

        clients.append(
            ClientAccount(
                client_id=cid,
                client_name=f"{profile.value.replace('_', ' ').title()} Account {i + 1:02d}",
                profile_type=profile,
                risk_tier=risk_tier,
                initial_cash_inr=initial_cash,
                horizon_years=horizon,
                esg_restricted=esg,
                ips=ips,
            )
        )

    return clients


def _generate_trading_dates(n_days: int, start_date: dt.date = dt.date(2025, 1, 1)) -> list[str]:
    dates: list[str] = []
    cur = start_date
    while len(dates) < n_days:
        if cur.weekday() < 5:  # Mon-Fri
            dates.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return dates


def simulate_universe(
    seed: int = 42,
    n_days: int = DEFAULT_TRADING_DAYS,
    num_clients: int = DEFAULT_NUM_CLIENTS,
    inject_shocks: bool = True,
) -> SimulatedUniverse:
    """
    Generate a full deterministic multi-asset market simulation with:
      - Correlated 4-factor log-returns (equity, rate, credit spread, gold)
      - Realistic point-in-time bond yields & ratings
      - 4 adverse regime shocks (rate hike, flash crash, AA->BB downgrade, credit stress)
    """
    rng = np.random.default_rng(seed)
    assets = build_asset_universe()
    asset_map = {a.asset_id: a for a in assets}
    clients = build_clients(rng, num_clients=num_clients)
    trade_dates = _generate_trading_dates(n_days)
    n_assets = len(assets)

    # Initial reference prices (INR) & annualized base yields/drifts
    prices = np.zeros((n_days, n_assets), dtype=np.float64)
    base_yield_bps = np.zeros(n_assets, dtype=np.float64)
    ann_drift = np.zeros(n_assets, dtype=np.float64)
    idio_vol = np.zeros(n_assets, dtype=np.float64)
    beta_eq = np.zeros(n_assets, dtype=np.float64)
    beta_credit = np.zeros(n_assets, dtype=np.float64)
    beta_gold = np.zeros(n_assets, dtype=np.float64)

    for j, a in enumerate(assets):
        if a.asset_class == AssetClass.GOVT_BOND:
            prices[0, j] = 1000.0
            base_yield_bps[j] = 685.0 + 12.0 * a.duration_years
            ann_drift[j] = base_yield_bps[j] / 10_000.0
            idio_vol[j] = 0.008
        elif a.asset_class == AssetClass.CORP_BOND:
            prices[0, j] = 1000.0
            spread = {5: 65.0, 4: 135.0, 3: 245.0, 2: 390.0}.get(a.initial_rating_rank, 150.0)
            base_yield_bps[j] = 695.0 + 10.0 * a.duration_years + spread
            ann_drift[j] = base_yield_bps[j] / 10_000.0
            idio_vol[j] = 0.012 + (5 - a.initial_rating_rank) * 0.006
            beta_credit[j] = {5: 0.25, 4: 0.55, 3: 0.90, 2: 1.35}.get(a.initial_rating_rank, 0.5)
        elif a.asset_class == AssetClass.LIQUID:
            prices[0, j] = 1000.0
            base_yield_bps[j] = 635.0
            ann_drift[j] = 0.0635
            idio_vol[j] = 0.0015
        elif a.asset_class == AssetClass.GOLD:
            prices[0, j] = 600.0 if j % 2 == 0 else 620.0
            ann_drift[j] = 0.092
            idio_vol[j] = 0.035
            beta_gold[j] = 0.95
        else:  # EQUITY
            prices[0, j] = float(rng.uniform(180.0, 520.0))
            sector_drift = {
                "TECHNOLOGY": 0.145,
                "BANKING": 0.132,
                "HEALTHCARE": 0.125,
                "RENEWABLES": 0.155,
                "FOSSIL_ENERGY": 0.118,
                "TOBACCO_FMCG": 0.112,
            }.get(a.sector, 0.125)
            ann_drift[j] = sector_drift
            idio_vol[j] = 0.105
            beta_eq[j] = 1.05 if a.sector in ("TECHNOLOGY", "RENEWABLES") else 0.92

    # 4-factor correlation: [equity, rate_change, credit_spread_change, gold]
    factor_corr = np.array([
        [ 1.00,  0.10, -0.55, -0.22],
        [ 0.10,  1.00,  0.20, -0.15],
        [-0.55,  0.20,  1.00,  0.18],
        [-0.22, -0.15,  0.18,  1.00],
    ], dtype=np.float64)
    chol = np.linalg.cholesky(factor_corr)

    dt_step = 1.0 / 252.0
    sqrt_dt = math.sqrt(dt_step)
    live_yield_bps = base_yield_bps.copy()

    bars_by_day: list[list[MarketBar]] = []
    ratings_by_day: list[dict[str, int]] = []
    shock_tags_by_day: list[str | None] = []

    for d in range(n_days):
        shock_tag: str | None = None

        if d > 0:
            vol_mult = 1.0
            eq_shock = 0.0
            rate_shock_bps = 0.0
            credit_shock_bps = 0.0
            gold_shock = 0.0

            if inject_shocks:
                if 110 <= d <= 124:
                    shock_tag = "RATE_HIKE_SHOCK"
                    vol_mult = 1.35
                    rate_shock_bps = 12.0   # ~+180 bps cumulative over 15 days
                    eq_shock = -0.0025
                elif 210 <= d <= 219:
                    shock_tag = "EQUITY_FLASH_CRASH"
                    vol_mult = 2.60
                    eq_shock = -0.022       # ~-20% cumulative equity drawdown
                    credit_shock_bps = 14.0
                    rate_shock_bps = -4.0   # Flight to quality in G-Secs
                    gold_shock = 0.008
                elif d == DOWNGRADE_DAY_INDEX:
                    shock_tag = "CREDIT_DOWNGRADE_BB"
                    vol_mult = 1.40
                    credit_shock_bps = 18.0
                elif 370 <= d <= 399:
                    shock_tag = "CREDIT_STRESS_VOL"
                    vol_mult = 2.00
                    eq_shock = -0.0020
                    credit_shock_bps = 5.0
                    gold_shock = 0.0020

            z = chol @ rng.standard_normal(4)
            f_eq = eq_shock + z[0] * (0.145 * vol_mult) * sqrt_dt
            f_rate_bps = rate_shock_bps + z[1] * (45.0 * vol_mult) * sqrt_dt
            f_credit_bps = credit_shock_bps + z[2] * (55.0 * vol_mult) * sqrt_dt
            f_gold = gold_shock + z[3] * (0.115 * vol_mult) * sqrt_dt

            eps = rng.standard_normal(n_assets)
            for j, a in enumerate(assets):
                carry = ann_drift[j] * dt_step
                noise = eps[j] * (idio_vol[j] * vol_mult) * sqrt_dt

                if a.asset_class == AssetClass.GOVT_BOND:
                    dy_bps = f_rate_bps
                    live_yield_bps[j] = max(350.0, live_yield_bps[j] + dy_bps)
                    log_ret = carry - a.duration_years * (dy_bps / 10_000.0) + noise
                elif a.asset_class == AssetClass.CORP_BOND:
                    dy_bps = f_rate_bps + beta_credit[j] * f_credit_bps
                    extra_shock = 0.0
                    if inject_shocks and a.asset_id == DOWNGRADE_ASSET_ID and d == DOWNGRADE_DAY_INDEX:
                        dy_bps += 360.0
                        extra_shock = -0.15  # Immediate credit-event gap down
                    live_yield_bps[j] = max(400.0, live_yield_bps[j] + dy_bps)
                    log_ret = carry - a.duration_years * (dy_bps / 10_000.0) + extra_shock + noise
                elif a.asset_class == AssetClass.LIQUID:
                    log_ret = max(0.0, carry + noise)  # T-bill accrual floor
                elif a.asset_class == AssetClass.GOLD:
                    log_ret = carry + beta_gold[j] * f_gold + noise
                else:  # EQUITY
                    log_ret = carry + beta_eq[j] * f_eq + noise

                # Log-return update guarantees strictly positive prices
                prices[d, j] = round(max(1.0, prices[d - 1, j] * math.exp(log_ret)), 4)

        day_ratings: dict[str, int] = {}
        day_bars: list[MarketBar] = []
        for j, a in enumerate(assets):
            rank = a.initial_rating_rank
            if inject_shocks and a.asset_id == DOWNGRADE_ASSET_ID and d >= DOWNGRADE_DAY_INDEX:
                rank = RATING_TO_RANK["BB"]  # Downgraded AA (4) -> BB (1)
            day_ratings[a.asset_id] = rank
            day_bars.append(
                MarketBar(
                    day_index=d,
                    trade_date=trade_dates[d],
                    asset_id=a.asset_id,
                    close_price=float(prices[d, j]),
                    rating_rank=rank,
                    rating_label=RANK_TO_RATING[rank],
                    yield_bps=round(float(live_yield_bps[j]), 2),
                    shock_tag=shock_tag,
                )
            )

        bars_by_day.append(day_bars)
        ratings_by_day.append(day_ratings)
        shock_tags_by_day.append(shock_tag)

    return SimulatedUniverse(
        seed=seed,
        n_days=n_days,
        trade_dates=trade_dates,
        assets=assets,
        asset_map=asset_map,
        clients=clients,
        bars_by_day=bars_by_day,
        prices_matrix=prices,
        ratings_by_day=ratings_by_day,
        shock_tags_by_day=shock_tags_by_day,
    )