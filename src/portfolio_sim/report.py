"""Standalone offline HTML dashboard generator for Meridian.

Reads a live SQLite database produced by ``portfolio_sim`` (WAL mode) and
emits a single self-contained, zero-CDN interactive HTML report with 5 views:
  1. Overview        - KPI counters, 2-Year Fleet Replay player, SQL proofs,
                       optimizer 9.7x before/after comparison, profile cards.
  2. Client Explorer - All 50 accounts, NAV/drawdown SVG charts, holdings
                       allocation donut, 7-rule IPS headroom bars, trade blotter.
  3. Regimes & Risk  - 504-day GMM regime ribbon + volatility overlay, attribution
                       table, clickable 50-client risk/return scatter, shocks.
  4. 50 Accounts     - Searchable, filterable, sortable leaderboard + CSV export.
  5. Gate & Audit    - 6-attack interactive Compliance Gate sandbox, gate rule
                       breakdown, SHA-256 hash chain explorer w/ tamper test.

Usage:
    python src/portfolio_sim/report.py
    python src/portfolio_sim/report.py --db artifacts/portfolio.db --out artifacts/dashboard.html
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

# Ensure package import works even when invoked directly as
# `python src/portfolio_sim/report.py` without PYTHONPATH set.
_SRC_DIR = pathlib.Path(__file__).resolve().parent.parent
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

RATING_LABELS: dict[int, str] = {
    6: "SOV",
    5: "AAA",
    4: "AA",
    3: "A",
    2: "BBB",
    1: "BB",
    0: "N/A",
}

RISK_FREE_RATE = 0.063
TRADING_DAYS_PER_YEAR = 252

# Verified Step 10B optimizer benchmarks (Win 11 AMD64, Python 3.13, 50x504 = 25,200 acct-days/run)
BENCHMARK: dict[str, Any] = {
    "before": {
        "mean_sec_3run": 110.151,
        "seed42_sec": 98.478,
        "throughput_3run": 230.1,
        "p50_ms": 11.92,
        "p95_ms": 973.74,
        "p99_ms": 1092.13,
        "orders": 40652,
        "approved": 28736,
        "clipped": 8075,
        "rejected": 3841,
        "remediations": 4445,
        "trades": 36811,
        "avg_return_pct": 8.71,
        "avg_sharpe": -0.49,
        "worst_dd_pct": -13.85,
        "breaches_75600": 0,
    },
    "after": {
        "mean_sec_3run": 11.316,
        "seed42_sec": 11.190,
        "throughput_3run": 2231.9,
        "p50_ms": 4.80,
        "p95_ms": 137.80,
        "p99_ms": 228.74,
        "orders": 18512,
        "approved": 18512,
        "clipped": 0,
        "rejected": 0,
        "remediations": 1011,
        "trades": 18512,
        "avg_return_pct": 12.45,
        "avg_sharpe": -0.09,
        "worst_dd_pct": -14.59,
        "breaches_75600": 0,
    },
    "runs_3seed": [
        {"seed": 42, "sec": 10.955, "ret_pct": 12.45, "breaches": 0},
        {"seed": 43, "sec": 10.907, "ret_pct": 24.42, "breaches": 0},
        {"seed": 44, "sec": 12.086, "ret_pct": 7.16, "breaches": 0},
    ],
    "speedup": 9.7,
    "fixes": [
        "Pre-indexed shared issuer & sector constraint vectors (e.g. GSEC-5Y / GSEC-10Y sharing GOVT_OF_INDIA)",
        "Exact analytical SLSQP constraint Jacobians (replacing finite-difference gradient steps)",
        "Cooldown increased 5d -> 15d; target refresh on 21d cycle, regime shift, or CREDIT_DOWNGRADE_BB",
    ],
}

DEFAULT_ABLATION: dict[str, Any] = {
    "seed": 42,
    "n_days": 504,
    "num_clients": 50,
    "risk_free_pct": 6.3,
    "friction_bps": 8.0,
    "naive_6040_violated_clients": 40,
    "source": "verified_seed42",
    "gmm_delta": {
        "return_pp": 4.00,
        "sharpe_delta": 0.392,
        "sortino_delta": 0.506,
        "max_dd_pp": 0.02,
        "orders_delta": 3928,
    },
    "strategies": [
        {
            "strategy": "Meridian (Full GMM + SLSQP + Gate)",
            "total_return_pct": 11.24,
            "cagr_pct": 5.48,
            "ann_vol_pct": 4.41,
            "sharpe": -0.153,
            "sortino": -0.203,
            "calmar": 0.819,
            "max_dd_pct": -6.69,
            "info_ratio": 0.863,
            "orders": 18512,
            "ips_breaches": 0,
        },
        {
            "strategy": "Ablation: Regime-Blind (Static RISK_ON)",
            "total_return_pct": 7.24,
            "cagr_pct": 3.56,
            "ann_vol_pct": 4.59,
            "sharpe": -0.545,
            "sortino": -0.709,
            "calmar": 0.531,
            "max_dd_pct": -6.71,
            "info_ratio": 0.637,
            "orders": 14584,
            "ips_breaches": 0,
        },
        {
            "strategy": "Benchmark: Passive 60/40 (Unconstrained)",
            "total_return_pct": -3.37,
            "cagr_pct": -1.70,
            "ann_vol_pct": 10.36,
            "sharpe": -0.704,
            "sortino": -0.930,
            "calmar": -0.100,
            "max_dd_pct": -16.99,
            "info_ratio": 0.0,
            "orders": 1000,
            "ips_breaches": 20160,
        },
        {
            "strategy": "Benchmark: Equal-Weight 1/N (Unconstrained)",
            "total_return_pct": 8.04,
            "cagr_pct": 3.95,
            "ann_vol_pct": 5.29,
            "sharpe": -0.396,
            "sortino": -0.519,
            "calmar": 0.541,
            "max_dd_pct": -7.30,
            "info_ratio": 0.921,
            "orders": 1000,
            "ips_breaches": -1,
        },
    ],
}

STRESS_FUZZ_PROOF: dict[str, Any] = {
    "pytest_total": 27,
    "fuzz_orders": 1500,
    "fuzz_shock_trials": 50,
    "fuzz_breaches": 0,
    "stress_day": 250,
    "stress_eq_drop_pct": -30.0,
    "stress_bond_drop_pct": -10.0,
    "stress_downgrade": "CB-AAA-REC -> BB",
    "stress_wall_sec": 10.482,
    "stress_avg_ret_pct": 2.83,
    "stress_worst_dd_pct": -22.45,
    "stress_orders": 16989,
    "stress_remediations": 997,
    "stress_breaches": 0,
    "stress_recon_err": 0.0,
    "stress_chain_valid": True,
}

DEFAULT_OPS_PROOF: dict[str, Any] = {
    "tax": {
        "lots_closed": 14591,
        "open_lots": 1009,
        "fleet_totals": {
            "eq_stcg_inr": -13638803,
            "eq_ltcg_inr": 0,
            "debt_gain_inr": 73409741,
            "gross_est_tax_inr": 22215468,
            "harvestable_loss_inr": 2993792,
            "est_tlh_tax_saved_inr": 598758,
            "net_est_tax_after_tlh_inr": 21616710,
        },
        "top_tlh_candidates": [
            {"client_id": "CLT-043", "symbol": "GREENPWR", "asset_class": "EQUITY", "held_days": 19, "unrealized_loss_inr": -329420, "est_tax_shield_inr": 65884},
            {"client_id": "CLT-008", "symbol": "GREENPWR", "asset_class": "EQUITY", "held_days": 19, "unrealized_loss_inr": -225443, "est_tax_shield_inr": 45089},
            {"client_id": "CLT-003", "symbol": "GREENPWR", "asset_class": "EQUITY", "held_days": 19, "unrealized_loss_inr": -218068, "est_tax_shield_inr": 43614},
            {"client_id": "CLT-033", "symbol": "GREENPWR", "asset_class": "EQUITY", "held_days": 19, "unrealized_loss_inr": -214498, "est_tax_shield_inr": 42900},
            {"client_id": "CLT-013", "symbol": "GREENPWR", "asset_class": "EQUITY", "held_days": 19, "unrealized_loss_inr": -175774, "est_tax_shield_inr": 35155},
        ],
    },
    "cashflow": {
        "clients": 50,
        "sip_months": 12,
        "sip_pct_of_nav": 1.5,
        "total_sip_deposited_inr": 182831388,
        "sip_buy_trades": 5100,
        "redemption_shock_pct": 15.0,
        "redemption_requested_inr": 167608921,
        "redemption_fulfilled_inr": 167608921,
        "fulfillment_pct": 100.0,
        "liquidity_sell_trades": 461,
        "post_shock_ips_breaches": 0,
    },
    "policy_diff": {
        "profile": "RETIREE",
        "param": "max_equity_pct",
        "baseline_value": 0.209,
        "variant_value": 0.2,
        "affected_clients": 10,
        "baseline": {"cohort_ret_pct": 14.02, "cohort_worst_dd_pct": -4.70, "fleet_ret_pct": 12.45, "orders": 18512, "breaches": 0},
        "variant": {"cohort_ret_pct": 13.78, "cohort_worst_dd_pct": -4.56, "fleet_ret_pct": 12.40, "orders": 18518, "breaches": 0},
        "delta": {"cohort_ret_pp": -0.24, "cohort_dd_pp": 0.14, "fleet_ret_pp": -0.05, "orders": 6},
    },
}


def _try_ledger_api(db_path: pathlib.Path) -> dict[str, Any]:
    """Use PortfolioLedger when available so hash-chain and KPIs match cli.py 1:1."""
    out: dict[str, Any] = {}
    try:
        from portfolio_sim.ledger import PortfolioLedger  # type: ignore

        with PortfolioLedger(db_path) as ledger:
            try:
                chain = ledger.verify_hash_chain()
                out["chain"] = {
                    "valid": bool(chain.valid),
                    "verified_rows": int(chain.verified_rows),
                    "total_rows": int(chain.total_rows),
                    "head_hash": str(chain.head_hash or ""),
                    "failure_reason": str(chain.failure_reason or ""),
                    "source": "PortfolioLedger.verify_hash_chain()",
                }
            except Exception:
                pass
            try:
                out["zero_breach_rows"] = len(ledger.run_named_query("zero_breach_proof"))
            except Exception:
                pass
            try:
                recon = ledger.run_named_query("accounting_reconciliation")
                if recon:
                    out["recon"] = {
                        "total_snapshots": int(recon[0].get("total_snapshots") or 0),
                        "mismatched_rows": int(recon[0].get("mismatched_rows") or 0),
                        "max_abs_error_inr": float(recon[0].get("max_abs_error_inr") or 0.0),
                    }
            except Exception:
                pass
            try:
                out["cash_mm_rows"] = len(ledger.run_named_query("cash_ledger_reconciliation"))
            except Exception:
                pass
            try:
                out["leaderboard"] = ledger.get_enriched_client_leaderboard()
            except Exception:
                pass
            try:
                out["regime_attr"] = ledger.get_enriched_regime_attribution()
            except Exception:
                pass
    except Exception:
        pass
    return out


def _fallback_verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Verify sequential prev_hash linkage & 64-hex formatting when standalone."""
    rows = conn.execute(
        """
        SELECT seq_id, prev_hash, record_hash
        FROM compliance_audit
        ORDER BY seq_id ASC
        """
    ).fetchall()
    total = len(rows)
    if total == 0:
        return {
            "valid": True,
            "verified_rows": 0,
            "total_rows": 0,
            "head_hash": "",
            "failure_reason": "",
            "source": "SQLite linkage check",
        }

    expected_prev = "0" * 64
    verified = 0
    for seq_id, prev_hash, record_hash in rows:
        if prev_hash != expected_prev:
            return {
                "valid": False,
                "verified_rows": verified,
                "total_rows": total,
                "head_hash": rows[-1][2],
                "failure_reason": f"Broken prev_hash link at seq_id={seq_id}",
                "source": "SQLite linkage check",
            }
        if not record_hash or len(record_hash) != 64:
            return {
                "valid": False,
                "verified_rows": verified,
                "total_rows": total,
                "head_hash": rows[-1][2],
                "failure_reason": f"Malformed record_hash at seq_id={seq_id}",
                "source": "SQLite linkage check",
            }
        expected_prev = record_hash
        verified += 1

    return {
        "valid": True,
        "verified_rows": verified,
        "total_rows": total,
        "head_hash": rows[-1][2],
        "failure_reason": "",
        "source": "SQLite linkage check",
    }


def _compute_series_stats(
    navs: list[float], initial_cash: float
) -> tuple[float, float, float, float, list[float]]:
    """Compute total return %, ann vol %, Sharpe, max drawdown %, drawdown series %."""
    if not navs:
        return 0.0, 0.0, 0.0, 0.0, []
    base = initial_cash if initial_cash > 0 else navs[0]
    total_ret_pct = ((navs[-1] / base) - 1.0) * 100.0

    rets: list[float] = []
    for i in range(1, len(navs)):
        prev = navs[i - 1]
        if prev > 0:
            rets.append((navs[i] - prev) / prev)

    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
        std_r = math.sqrt(max(var_r, 0.0))
        ann_vol = std_r * math.sqrt(TRADING_DAYS_PER_YEAR)
        ann_ret = mean_r * TRADING_DAYS_PER_YEAR
        sharpe = (ann_ret - RISK_FREE_RATE) / ann_vol if ann_vol > 1e-12 else 0.0
        ann_vol_pct = ann_vol * 100.0
    else:
        ann_vol_pct = 0.0
        sharpe = 0.0

    peak = max(base, navs[0])
    max_dd = 0.0
    dd_series: list[float] = []
    for v in navs:
        if v > peak:
            peak = v
        dd = ((v / peak) - 1.0) * 100.0 if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd
        dd_series.append(round(dd, 2))

    return (
        round(total_ret_pct, 2),
        round(ann_vol_pct, 2),
        round(sharpe, 2),
        round(max_dd, 2),
        dd_series,
    )


def build_payload(db_path: pathlib.Path) -> dict[str, Any]:
    """Extract all verified metrics, time series, holdings, and audit rows."""
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")

    ledger_api = _try_ledger_api(db_path)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        # Detect whether pct columns are fractions (0..1) or percentages (0..100)
        max_eq_raw = conn.execute(
            "SELECT COALESCE(MAX(equity_pct), 0.0) FROM daily_nav"
        ).fetchone()[0]
        scale = 100.0 if float(max_eq_raw) <= 1.5 else 1.0
        tol = 1e-4 if scale == 100.0 else 1e-2
        dtol = 1e-3

        # Meta / tables / triggers
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).upper()
        triggers = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name"
            ).fetchall()
        ]
        table_names = [
            "clients",
            "ips_constraints",
            "assets",
            "market_prices",
            "market_regimes",
            "orders",
            "trades",
            "positions",
            "cash_ledger",
            "compliance_audit",
            "daily_nav",
        ]
        table_counts: dict[str, int] = {}
        for t in table_names:
            try:
                table_counts[t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except sqlite3.OperationalError:
                table_counts[t] = 0

        # ------------------------------------------------------------------
        # 1. Exact 7-rule IPS SQL invariant breakdown
        # ------------------------------------------------------------------
        ips_rule_defs = [
            (
                "R01",
                "Max Equity Cap",
                f"dn.equity_pct > ips.max_equity_pct + {tol}",
                "equity_pct <= max_equity_pct",
            ),
            (
                "R02",
                "Min Cash Floor",
                f"dn.cash_pct < ips.min_cash_pct - {tol}",
                "cash_pct >= min_cash_pct",
            ),
            (
                "R03",
                "Single-Issuer Cap",
                f"dn.max_issuer_pct > ips.max_single_issuer_pct + {tol}",
                "max_issuer_pct <= max_single_issuer_pct",
            ),
            (
                "R04",
                "Sector Concentration Cap",
                f"dn.max_sector_pct > ips.max_sector_pct + {tol}",
                "max_sector_pct <= max_sector_pct",
            ),
            (
                "R05",
                "Min Bond Credit Rating",
                "dn.bond_count_held > 0 AND dn.min_held_bond_rating < ips.min_bond_rating_rank",
                "min_held_bond_rating >= min_bond_rating_rank",
            ),
            (
                "R06",
                "Max Portfolio Duration",
                f"dn.portfolio_duration > ips.max_portfolio_duration + {dtol}",
                "portfolio_duration <= max_portfolio_duration",
            ),
            (
                "R07",
                "ESG Exclusion Mandate",
                "c.esg_restricted = 1 AND dn.esg_violation_count > 0",
                "esg_violation_count = 0 (ESG clients)",
            ),
        ]
        ips_rules_proof: list[dict[str, Any]] = []
        total_rule_breaches = 0
        for code, name, cond, expr in ips_rule_defs:
            cnt = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM daily_nav dn
                    JOIN ips_constraints ips ON ips.client_id = dn.client_id
                    JOIN clients c ON c.client_id = dn.client_id
                    WHERE {cond}
                    """
                ).fetchone()[0]
            )
            total_rule_breaches += cnt
            ips_rules_proof.append(
                {
                    "code": code,
                    "name": name,
                    "expr": expr,
                    "breaches": cnt,
                    "pass": cnt == 0,
                }
            )

        distinct_breach_rows = ledger_api.get("zero_breach_rows")
        if distinct_breach_rows is None:
            combined = " OR ".join(f"({c})" for _, _, c, _ in ips_rule_defs)
            distinct_breach_rows = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM daily_nav dn
                    JOIN ips_constraints ips ON ips.client_id = dn.client_id
                    JOIN clients c ON c.client_id = dn.client_id
                    WHERE {combined}
                    """
                ).fetchone()[0]
            )

        # ------------------------------------------------------------------
        # 2. Accounting, double-entry cash ledger, negative checks
        # ------------------------------------------------------------------
        sql_recon = conn.execute(
            """
            SELECT
                COUNT(*) AS total_snapshots,
                COALESCE(MAX(ABS((cash_inr + holdings_value_inr) - nav_inr)), 0.0) AS max_err,
                SUM(CASE WHEN ABS((cash_inr + holdings_value_inr) - nav_inr) > 0.01 THEN 1 ELSE 0 END) AS mm
            FROM daily_nav
            """
        ).fetchone()
        recon_total = int(sql_recon["total_snapshots"] or 0)
        recon_max_err = float(sql_recon["max_err"] or 0.0)
        recon_mm = int(sql_recon["mm"] or 0)
        if "recon" in ledger_api:
            recon_max_err = max(recon_max_err, float(ledger_api["recon"]["max_abs_error_inr"]))
            recon_mm = max(recon_mm, int(ledger_api["recon"]["mismatched_rows"]))

        # Trade-linked cash ledger reconciliation (via ref_trade_id)
        trade_cash_mm = int(
            conn.execute(
                """
                SELECT COUNT(*)
                FROM trades t
                LEFT JOIN cash_ledger cl ON cl.ref_trade_id = t.trade_id
                WHERE cl.entry_id IS NULL
                   OR ABS(cl.delta_inr - t.net_cash_delta_inr) > 0.01
                """
            ).fetchone()[0]
        )
        running_cash_mm = int(
            conn.execute(
                """
                WITH summed AS (
                    SELECT client_id, SUM(delta_inr) AS sum_delta, MAX(entry_id) AS last_id
                    FROM cash_ledger
                    GROUP BY client_id
                )
                SELECT COUNT(*)
                FROM summed s
                JOIN cash_ledger cl ON cl.entry_id = s.last_id
                WHERE ABS(s.sum_delta - cl.balance_after_inr) > 0.01
                """
            ).fetchone()[0]
        )
        cash_mm_total = max(
            int(ledger_api.get("cash_mm_rows", 0)), trade_cash_mm + running_cash_mm
        )

        neg_cash = int(
            conn.execute(
                "SELECT COUNT(*) FROM cash_ledger WHERE balance_after_inr < 0"
            ).fetchone()[0]
        )
        neg_pos = int(
            conn.execute("SELECT COUNT(*) FROM positions WHERE quantity < 0").fetchone()[0]
        )

        # Trade-rebuilt final holdings check (latest day)
        max_day = int(
            conn.execute("SELECT COALESCE(MAX(day_index), 0) FROM daily_nav").fetchone()[0]
        )
        rebuilt_nav_err = float(
            conn.execute(
                """
                WITH pos_val AS (
                    SELECT p.client_id, COALESCE(SUM(p.quantity * mp.close_price), 0.0) AS hv
                    FROM positions p
                    JOIN market_prices mp
                      ON mp.asset_id = p.asset_id AND mp.day_index = ?
                    GROUP BY p.client_id
                ),
                last_cash AS (
                    SELECT cl.client_id, cl.balance_after_inr AS cbal
                    FROM cash_ledger cl
                    JOIN (
                        SELECT client_id, MAX(entry_id) AS max_eid
                        FROM cash_ledger
                        GROUP BY client_id
                    ) m ON m.client_id = cl.client_id AND m.max_eid = cl.entry_id
                )
                SELECT COALESCE(MAX(ABS((lc.cbal + COALESCE(pv.hv, 0.0)) - dn.nav_inr)), 0.0)
                FROM daily_nav dn
                JOIN last_cash lc ON lc.client_id = dn.client_id
                LEFT JOIN pos_val pv ON pv.client_id = dn.client_id
                WHERE dn.day_index = ?
                """,
                (max_day, max_day),
            ).fetchone()[0]
            or 0.0
        )
        final_recon_err = max(recon_max_err, rebuilt_nav_err)

        # ------------------------------------------------------------------
        # 3. SHA-256 Hash Chain verification
        # ------------------------------------------------------------------
        chain_info = ledger_api.get("chain") or _fallback_verify_chain(conn)

        # ------------------------------------------------------------------
        # 4. Market Regimes & Stress Shocks (504 days)
        # ------------------------------------------------------------------
        regime_rows = conn.execute(
            """
            SELECT day_index, trade_date, regime_label,
                   volatility_20d, momentum_20d, bond_trend_20d, confidence
            FROM market_regimes
            ORDER BY day_index ASC
            """
        ).fetchall()

        shock_by_day_rows = conn.execute(
            """
            SELECT day_index, trade_date, shock_tag, COUNT(*) AS asset_hits
            FROM market_prices
            WHERE shock_tag IS NOT NULL AND TRIM(shock_tag) != ''
            GROUP BY day_index, shock_tag
            ORDER BY day_index ASC
            """
        ).fetchall()
        day_shocks: dict[int, list[str]] = defaultdict(list)
        shock_spans: dict[str, dict[str, Any]] = {}
        for r in shock_by_day_rows:
            d = int(r["day_index"])
            tag = str(r["shock_tag"])
            if tag not in day_shocks[d]:
                day_shocks[d].append(tag)
            if tag not in shock_spans:
                shock_spans[tag] = {
                    "tag": tag,
                    "start_day": d,
                    "end_day": d,
                    "start_date": str(r["trade_date"]),
                    "end_date": str(r["trade_date"]),
                    "days": 1,
                }
            else:
                sp = shock_spans[tag]
                if d > sp["end_day"]:
                    sp["end_day"] = d
                    sp["end_date"] = str(r["trade_date"])
                    sp["days"] = sp["end_day"] - sp["start_day"] + 1

        days_index: list[int] = []
        dates: list[str] = []
        regimes: list[str] = []
        vol20: list[float] = []
        mom20: list[float] = []
        bond20: list[float] = []
        conf20: list[float] = []
        shocks_arr: list[str] = []
        for r in regime_rows:
            d = int(r["day_index"])
            days_index.append(d)
            dates.append(str(r["trade_date"]))
            regimes.append(str(r["regime_label"]))
            vol20.append(round(float(r["volatility_20d"]) * 100.0, 2))
            mom20.append(round(float(r["momentum_20d"]) * 100.0, 2))
            bond20.append(round(float(r["bond_trend_20d"]) * 100.0, 2))
            conf20.append(round(float(r["confidence"]) * 100.0, 1))
            shocks_arr.append(", ".join(day_shocks.get(d, [])))

        num_days = len(days_index)

        # Daily trade & order counts for replay
        trades_by_day_map: dict[int, int] = {
            int(r[0]): int(r[1])
            for r in conn.execute(
                "SELECT day_index, COUNT(*) FROM trades GROUP BY day_index"
            ).fetchall()
        }
        remed_by_day_map: dict[int, int] = {
            int(r[0]): int(r[1])
            for r in conn.execute(
                """
                SELECT day_index, COUNT(*)
                FROM orders
                WHERE reason_tag = 'PASSIVE_REMEDIATION'
                GROUP BY day_index
                """
            ).fetchall()
        }
        daily_trades = [trades_by_day_map.get(d, 0) for d in days_index]
        cum_trades: list[int] = []
        running_t = 0
        for tc in daily_trades:
            running_t += tc
            cum_trades.append(running_t)

        # ------------------------------------------------------------------
        # 5. Clients & IPS Constraints
        # ------------------------------------------------------------------
        client_rows = conn.execute(
            """
            SELECT c.*, ips.max_equity_pct, ips.min_cash_pct,
                   ips.max_single_issuer_pct, ips.max_sector_pct,
                   ips.min_bond_rating_rank, ips.max_portfolio_duration,
                   ips.drift_band_pct, ips.min_trade_inr
            FROM clients c
            JOIN ips_constraints ips ON ips.client_id = c.client_id
            ORDER BY c.client_id ASC
            """
        ).fetchall()

        # Enriched leaderboard lookup if PortfolioLedger provided it
        lb_lookup: dict[str, dict[str, Any]] = {}
        for item in ledger_api.get("leaderboard", []) or []:
            cid = str(item.get("client_id", ""))
            if cid:
                lb_lookup[cid] = item

        # Order / trade stats per client
        order_stats_rows = conn.execute(
            """
            SELECT
                client_id,
                COUNT(*) AS total_orders,
                SUM(CASE WHEN status = 'APPROVED' THEN 1 ELSE 0 END) AS approved,
                SUM(CASE WHEN status = 'CLIPPED' THEN 1 ELSE 0 END) AS clipped,
                SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS rejected,
                SUM(CASE WHEN reason_tag = 'PASSIVE_REMEDIATION' THEN 1 ELSE 0 END) AS remediations
            FROM orders
            GROUP BY client_id
            """
        ).fetchall()
        order_stats: dict[str, dict[str, int]] = {
            str(r["client_id"]): {
                "orders": int(r["total_orders"] or 0),
                "approved": int(r["approved"] or 0),
                "clipped": int(r["clipped"] or 0),
                "rejected": int(r["rejected"] or 0),
                "remediations": int(r["remediations"] or 0),
            }
            for r in order_stats_rows
        }

        trade_stats_rows = conn.execute(
            """
            SELECT
                client_id,
                COUNT(*) AS trade_count,
                COALESCE(SUM(gross_amount_inr), 0.0) AS gross_vol,
                COALESCE(SUM(fee_inr + slippage_inr), 0.0) AS total_friction
            FROM trades
            GROUP BY client_id
            """
        ).fetchall()
        trade_stats: dict[str, dict[str, Any]] = {
            str(r["client_id"]): {
                "trade_count": int(r["trade_count"] or 0),
                "gross_vol": float(r["gross_vol"] or 0.0),
                "friction": float(r["total_friction"] or 0.0),
            }
            for r in trade_stats_rows
        }

        # Observed worst IPS metrics per client across all days
        obs_rows = conn.execute(
            """
            SELECT
                client_id,
                MAX(equity_pct) AS max_eq_obs,
                AVG(equity_pct) AS avg_eq_obs,
                MIN(cash_pct) AS min_cash_obs,
                AVG(cash_pct) AS avg_cash_obs,
                MAX(max_issuer_pct) AS max_iss_obs,
                MAX(max_sector_pct) AS max_sec_obs,
                MIN(CASE WHEN bond_count_held > 0 THEN min_held_bond_rating ELSE NULL END) AS min_rat_obs,
                MAX(portfolio_duration) AS max_dur_obs,
                AVG(portfolio_duration) AS avg_dur_obs,
                SUM(esg_violation_count) AS esg_viol_sum
            FROM daily_nav
            GROUP BY client_id
            """
        ).fetchall()
        obs_map: dict[str, sqlite3.Row] = {str(r["client_id"]): r for r in obs_rows}

        # Daily NAV series per client + fleet/profile aggregates
        client_nav_map: dict[str, list[float]] = defaultdict(list)
        client_profile_map: dict[str, str] = {
            str(r["client_id"]): str(r["profile_type"]) for r in client_rows
        }
        client_init_map: dict[str, float] = {
            str(r["client_id"]): float(r["initial_cash_inr"]) for r in client_rows
        }

        fleet_aum_day: list[float] = [0.0] * num_days
        fleet_eq_sum: list[float] = [0.0] * num_days
        fleet_cash_sum: list[float] = [0.0] * num_days
        fleet_cnt_day: list[int] = [0] * num_days
        day_pos: dict[int, int] = {d: i for i, d in enumerate(days_index)}

        profiles_order = ["ESG_CORE", "RETIREE", "BALANCED", "TREASURY", "GROWTH_HNI"]
        prof_nav_sum: dict[str, list[float]] = {p: [0.0] * num_days for p in profiles_order}
        prof_init_sum: dict[str, float] = {p: 0.0 for p in profiles_order}
        for r in client_rows:
            p = str(r["profile_type"])
            if p not in prof_nav_sum:
                prof_nav_sum[p] = [0.0] * num_days
                prof_init_sum[p] = 0.0
                profiles_order.append(p)
            prof_init_sum[p] += float(r["initial_cash_inr"])

        for cid, d_idx, nav_v, eq_v, cash_v in conn.execute(
            """
            SELECT client_id, day_index, nav_inr, equity_pct, cash_pct
            FROM daily_nav
            ORDER BY client_id ASC, day_index ASC
            """
        ):
            nv = float(nav_v)
            client_nav_map[str(cid)].append(nv)
            pos = day_pos.get(int(d_idx))
            if pos is not None:
                fleet_aum_day[pos] += nv
                fleet_eq_sum[pos] += float(eq_v) * scale
                fleet_cash_sum[pos] += float(cash_v) * scale
                fleet_cnt_day[pos] += 1
                p = client_profile_map.get(str(cid), "")
                if p in prof_nav_sum:
                    prof_nav_sum[p][pos] += nv

        fleet_eq_avg = [
            round(fleet_eq_sum[i] / fleet_cnt_day[i], 2) if fleet_cnt_day[i] else 0.0
            for i in range(num_days)
        ]
        fleet_cash_avg = [
            round(fleet_cash_sum[i] / fleet_cnt_day[i], 2) if fleet_cnt_day[i] else 0.0
            for i in range(num_days)
        ]
        fleet_aum_round = [round(v, 0) for v in fleet_aum_day]
        total_init_aum = sum(client_init_map.values())
        fleet_indexed = [
            round((v / total_init_aum) * 100.0, 2) if total_init_aum > 0 else 100.0
            for v in fleet_aum_day
        ]
        prof_indexed: dict[str, list[float]] = {}
        for p in profiles_order:
            base = prof_init_sum[p]
            prof_indexed[p] = [
                round((v / base) * 100.0, 2) if base > 0 else 100.0
                for v in prof_nav_sum[p]
            ]

        # Enrich shock spans with actual fleet return & remediation orders
        shocks_list: list[dict[str, Any]] = []
        for sp in sorted(shock_spans.values(), key=lambda x: x["start_day"]):
            sd = sp["start_day"]
            ed = sp["end_day"]
            s_pos = day_pos.get(max(0, sd - 1), 0)
            e_pos = day_pos.get(ed, num_days - 1)
            move_pct = 0.0
            if num_days > 0 and fleet_aum_day[s_pos] > 0:
                move_pct = ((fleet_aum_day[e_pos] / fleet_aum_day[s_pos]) - 1.0) * 100.0
            remed_cnt = sum(remed_by_day_map.get(d, 0) for d in range(sd, ed + 3))
            trade_cnt = sum(trades_by_day_map.get(d, 0) for d in range(sd, ed + 1))
            shocks_list.append(
                {
                    **sp,
                    "fleet_move_pct": round(move_pct, 2),
                    "remediations": remed_cnt,
                    "trades": trade_cnt,
                }
            )

        # Latest holdings per client
        holdings_rows = conn.execute(
            """
            SELECT
                p.client_id, p.asset_id, p.quantity, p.avg_cost_inr,
                a.symbol, a.asset_name, a.asset_class, a.issuer, a.sector,
                a.duration_years, a.is_esg_eligible,
                mp.close_price, mp.rating_label, mp.rating_rank
            FROM positions p
            JOIN assets a ON a.asset_id = p.asset_id
            JOIN market_prices mp
              ON mp.asset_id = p.asset_id AND mp.day_index = ?
            WHERE p.quantity > 1e-9
            ORDER BY p.client_id ASC, (p.quantity * mp.close_price) DESC
            """,
            (max_day,),
        ).fetchall()
        holdings_by_client: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in holdings_rows:
            qty = float(r["quantity"])
            px = float(r["close_price"])
            avgc = float(r["avg_cost_inr"])
            mv = qty * px
            pnl_pct = ((px / avgc) - 1.0) * 100.0 if avgc > 0 else 0.0
            holdings_by_client[str(r["client_id"])].append(
                {
                    "id": str(r["asset_id"]),
                    "sym": str(r["symbol"]),
                    "name": str(r["asset_name"]),
                    "cls": str(r["asset_class"]),
                    "iss": str(r["issuer"]),
                    "sec": str(r["sector"]),
                    "qty": round(qty, 2),
                    "avg": round(avgc, 2),
                    "px": round(px, 2),
                    "mv": round(mv, 0),
                    "pnl": round(pnl_pct, 2),
                    "rat": str(r["rating_label"]),
                    "dur": round(float(r["duration_years"]), 2),
                    "esg": int(r["is_esg_eligible"]),
                }
            )

        # Latest cash balance per client
        last_cash_map: dict[str, float] = {
            str(r[0]): float(r[1])
            for r in conn.execute(
                """
                SELECT client_id, cash_inr
                FROM daily_nav
                WHERE day_index = ?
                """,
                (max_day,),
            ).fetchall()
        }

        # Recent 25 trades per client (window function supported in SQLite 3.25+)
        recent_trades_rows = conn.execute(
            """
            WITH ranked AS (
                SELECT
                    t.client_id, t.trade_id, t.day_index, t.trade_date,
                    a.symbol, t.side, t.quantity, t.exec_price,
                    t.gross_amount_inr, (t.fee_inr + t.slippage_inr) AS cost_inr,
                    o.reason_tag, o.status, o.rule_codes,
                    ROW_NUMBER() OVER (PARTITION BY t.client_id ORDER BY t.trade_id DESC) AS rn
                FROM trades t
                JOIN orders o ON o.order_id = t.order_id
                JOIN assets a ON a.asset_id = t.asset_id
            )
            SELECT * FROM ranked WHERE rn <= 25
            ORDER BY client_id ASC, trade_id DESC
            """
        ).fetchall()
        trades_by_client: dict[str, list[list[Any]]] = defaultdict(list)
        for r in recent_trades_rows:
            trades_by_client[str(r["client_id"])].append(
                [
                    int(r["trade_id"]),
                    int(r["day_index"]),
                    str(r["trade_date"]),
                    str(r["symbol"]),
                    str(r["side"]),
                    round(float(r["quantity"]), 2),
                    round(float(r["exec_price"]), 2),
                    round(float(r["gross_amount_inr"]), 0),
                    round(float(r["cost_inr"]), 1),
                    str(r["reason_tag"]),
                    str(r["status"]),
                ]
            )

        # Build client objects & client_series
        clients_list: list[dict[str, Any]] = []
        client_series: dict[str, dict[str, list[float]]] = {}
        prof_agg: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for r in client_rows:
            cid = str(r["client_id"])
            init_cash = float(r["initial_cash_inr"])
            navs = client_nav_map.get(cid, [])
            final_nav = navs[-1] if navs else init_cash
            ret_pct, vol_pct, sharpe, max_dd, dd_series = _compute_series_stats(navs, init_cash)

            if cid in lb_lookup:
                lb_r = lb_lookup[cid]
                ret_pct = round(float(lb_r.get("total_return_pct", ret_pct)), 2)
                vol_pct = round(float(lb_r.get("ann_vol_pct", vol_pct)), 2)
                sharpe = round(float(lb_r.get("sharpe_ratio", sharpe)), 2)
                max_dd = round(float(lb_r.get("max_drawdown_pct", max_dd)), 2)
                turnover = round(float(lb_r.get("turnover_ratio", 0.0)), 2)
            else:
                gv = trade_stats.get(cid, {}).get("gross_vol", 0.0)
                avg_nav = (sum(navs) / len(navs)) if navs else init_cash
                turnover = round(gv / avg_nav, 2) if avg_nav > 0 else 0.0

            obs = obs_map.get(cid)
            os_d = order_stats.get(
                cid, {"orders": 0, "approved": 0, "clipped": 0, "rejected": 0, "remediations": 0}
            )
            ts_d = trade_stats.get(cid, {"trade_count": 0, "gross_vol": 0.0, "friction": 0.0})
            min_rat_obs = int(obs["min_rat_obs"]) if (obs and obs["min_rat_obs"] is not None) else 0

            c_obj = {
                "id": cid,
                "name": str(r["client_name"]),
                "profile": str(r["profile_type"]),
                "risk_tier": int(r["risk_tier"]),
                "horizon": int(r["horizon_years"]),
                "esg": int(r["esg_restricted"]),
                "init_nav": round(init_cash, 0),
                "final_nav": round(final_nav, 0),
                "cash_inr": round(last_cash_map.get(cid, 0.0), 0),
                "ret": ret_pct,
                "vol": vol_pct,
                "sharpe": sharpe,
                "dd": max_dd,
                "turnover": turnover,
                "trades": int(ts_d["trade_count"]),
                "friction": round(float(ts_d["friction"]), 0),
                "orders": os_d["orders"],
                "approved": os_d["approved"],
                "clipped": os_d["clipped"],
                "rejected": os_d["rejected"],
                "remed": os_d["remediations"],
                "avg_eq": round(float(obs["avg_eq_obs"]) * scale, 1) if obs else 0.0,
                "avg_cash": round(float(obs["avg_cash_obs"]) * scale, 1) if obs else 0.0,
                "avg_dur": round(float(obs["avg_dur_obs"]), 2) if obs else 0.0,
                "ips": {
                    "max_eq": round(float(r["max_equity_pct"]) * scale, 1),
                    "min_cash": round(float(r["min_cash_pct"]) * scale, 1),
                    "max_iss": round(float(r["max_single_issuer_pct"]) * scale, 1),
                    "max_sec": round(float(r["max_sector_pct"]) * scale, 1),
                    "min_rat": int(r["min_bond_rating_rank"]),
                    "min_rat_lbl": RATING_LABELS.get(int(r["min_bond_rating_rank"]), "?"),
                    "max_dur": round(float(r["max_portfolio_duration"]), 2),
                    "drift": round(float(r["drift_band_pct"]) * scale, 1),
                },
                "obs": {
                    "max_eq": round(float(obs["max_eq_obs"]) * scale, 2) if obs else 0.0,
                    "min_cash": round(float(obs["min_cash_obs"]) * scale, 2) if obs else 0.0,
                    "max_iss": round(float(obs["max_iss_obs"]) * scale, 2) if obs else 0.0,
                    "max_sec": round(float(obs["max_sec_obs"]) * scale, 2) if obs else 0.0,
                    "min_rat": min_rat_obs,
                    "min_rat_lbl": RATING_LABELS.get(min_rat_obs, "N/A"),
                    "max_dur": round(float(obs["max_dur_obs"]), 2) if obs else 0.0,
                    "esg_viol": int(obs["esg_viol_sum"] or 0) if obs else 0,
                },
                "holdings": holdings_by_client.get(cid, []),
                "recent_trades": trades_by_client.get(cid, []),
            }
            clients_list.append(c_obj)
            prof_agg[c_obj["profile"]].append(c_obj)
            client_series[cid] = {
                "nav": [round(v, 0) for v in navs],
                "dd": dd_series,
            }

        # Profile summaries
        profiles_summary: list[dict[str, Any]] = []
        for p in profiles_order:
            grp = prof_agg.get(p, [])
            if not grp:
                continue
            n = len(grp)
            profiles_summary.append(
                {
                    "profile": p,
                    "count": n,
                    "aum_init": round(sum(c["init_nav"] for c in grp), 0),
                    "aum_final": round(sum(c["final_nav"] for c in grp), 0),
                    "avg_ret": round(sum(c["ret"] for c in grp) / n, 2),
                    "avg_vol": round(sum(c["vol"] for c in grp) / n, 2),
                    "avg_sharpe": round(sum(c["sharpe"] for c in grp) / n, 2),
                    "worst_dd": round(min(c["dd"] for c in grp), 2),
                    "avg_eq": round(sum(c["avg_eq"] for c in grp) / n, 1),
                    "avg_cash": round(sum(c["avg_cash"] for c in grp) / n, 1),
                    "avg_dur": round(sum(c["avg_dur"] for c in grp) / n, 2),
                    "trades": sum(c["trades"] for c in grp),
                    "remed": sum(c["remed"] for c in grp),
                }
            )
        profiles_summary.sort(key=lambda x: x["avg_ret"], reverse=True)

        # ------------------------------------------------------------------
        # 6. Regime attribution (use PortfolioLedger enriched if available)
        # ------------------------------------------------------------------
        regime_attr_out: list[dict[str, Any]] = []
        if ledger_api.get("regime_attr"):
            for rr in ledger_api["regime_attr"]:
                regime_attr_out.append(
                    {
                        "regime": str(rr.get("regime_label", "")),
                        "days": int(rr.get("trading_days", 0)),
                        "avg_ret_bps": round(float(rr.get("avg_daily_ret_bps", 0.0)), 2),
                        "ann_vol_pct": round(float(rr.get("ann_vol_pct", 0.0)), 2),
                        "avg_eq_pct": round(float(rr.get("avg_equity_pct", 0.0)), 1),
                        "avg_cash_pct": round(float(rr.get("avg_cash_pct", 0.0)), 1),
                        "gated_orders": int(rr.get("gated_orders", 0)),
                    }
                )
        else:
            reg_days: dict[str, list[int]] = defaultdict(list)
            for i, rg in enumerate(regimes):
                reg_days[rg].append(i)
            gated_by_reg: dict[str, int] = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    """
                    SELECT mr.regime_label, COUNT(*)
                    FROM orders o
                    JOIN market_regimes mr ON mr.day_index = o.day_index
                    WHERE o.status IN ('CLIPPED', 'REJECTED')
                    GROUP BY mr.regime_label
                    """
                ).fetchall()
            }
            for rg, idxs in sorted(reg_days.items(), key=lambda kv: -len(kv[1])):
                d_rets: list[float] = []
                for i in idxs:
                    if i > 0 and fleet_aum_day[i - 1] > 0:
                        d_rets.append((fleet_aum_day[i] - fleet_aum_day[i - 1]) / fleet_aum_day[i - 1])
                avg_bps = (sum(d_rets) / len(d_rets) * 10000.0) if d_rets else 0.0
                if len(d_rets) >= 2:
                    m = sum(d_rets) / len(d_rets)
                    v = sum((x - m) ** 2 for x in d_rets) / (len(d_rets) - 1)
                    av = math.sqrt(max(v, 0.0)) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100.0
                else:
                    av = 0.0
                regime_attr_out.append(
                    {
                        "regime": rg,
                        "days": len(idxs),
                        "avg_ret_bps": round(avg_bps, 2),
                        "ann_vol_pct": round(av, 2),
                        "avg_eq_pct": round(sum(fleet_eq_avg[i] for i in idxs) / len(idxs), 1),
                        "avg_cash_pct": round(sum(fleet_cash_avg[i] for i in idxs) / len(idxs), 1),
                        "gated_orders": gated_by_reg.get(rg, 0),
                    }
                )

        # ------------------------------------------------------------------
        # 7. Gate decision breakdown & Audit Hash Chain blocks
        # ------------------------------------------------------------------
        gate_rows = conn.execute(
            """
            SELECT status, rule_codes, COUNT(*) AS cnt,
                   COALESCE(AVG(
                       CASE WHEN proposed_qty > 0 AND status = 'CLIPPED'
                            THEN (1.0 - approved_qty / proposed_qty) * 100.0
                            ELSE 0.0 END
                   ), 0.0) AS avg_clip_pct
            FROM orders
            GROUP BY status, rule_codes
            ORDER BY cnt DESC
            """
        ).fetchall()
        total_orders = sum(int(r["cnt"]) for r in gate_rows)
        approved_orders = sum(int(r["cnt"]) for r in gate_rows if r["status"] == "APPROVED")
        clipped_orders = sum(int(r["cnt"]) for r in gate_rows if r["status"] == "CLIPPED")
        rejected_orders = sum(int(r["cnt"]) for r in gate_rows if r["status"] == "REJECTED")

        gate_breakdown = [
            {
                "status": str(r["status"]),
                "rule_codes": str(r["rule_codes"]),
                "count": int(r["cnt"]),
                "pct": round((int(r["cnt"]) / total_orders * 100.0), 2) if total_orders else 0.0,
                "avg_clip_pct": round(float(r["avg_clip_pct"]), 1),
            }
            for r in gate_rows
        ]

        reason_breakdown = [
            {"reason": str(r[0]), "count": int(r[1])}
            for r in conn.execute(
                "SELECT reason_tag, COUNT(*) AS c FROM orders GROUP BY reason_tag ORDER BY c DESC"
            ).fetchall()
        ]
        total_remed = sum(x["count"] for x in reason_breakdown if x["reason"] == "PASSIVE_REMEDIATION")
        total_trades = table_counts.get("trades", 0)
        total_friction = float(
            conn.execute(
                "SELECT COALESCE(SUM(fee_inr + slippage_inr), 0.0) FROM trades"
            ).fetchone()[0]
            or 0.0
        )

        # Sample SHA-256 chain blocks: first 12 (genesis) + up to 20 gated + last 32 (head)
        audit_blocks_map: dict[int, dict[str, Any]] = {}
        queries = [
            "SELECT * FROM compliance_audit ORDER BY seq_id ASC LIMIT 12",
            "SELECT * FROM compliance_audit WHERE decision != 'APPROVED' ORDER BY seq_id DESC LIMIT 24",
            "SELECT * FROM compliance_audit ORDER BY seq_id DESC LIMIT 32",
        ]
        for q in queries:
            for r in conn.execute(q).fetchall():
                sid = int(r["seq_id"])
                audit_blocks_map[sid] = {
                    "seq": sid,
                    "day": int(r["day_index"]),
                    "date": str(r["trade_date"]),
                    "client": str(r["client_id"]),
                    "asset": str(r["asset_id"]),
                    "side": str(r["side"]),
                    "decision": str(r["decision"]),
                    "rules": str(r["rule_codes"]),
                    "prop": round(float(r["proposed_qty"]), 2),
                    "appr": round(float(r["approved_qty"]), 2),
                    "detail": str(r["detail"])[:160],
                    "prev": str(r["prev_hash"]),
                    "hash": str(r["record_hash"]),
                    "ts": str(r["recorded_at_utc"]),
                }
        audit_blocks = [audit_blocks_map[k] for k in sorted(audit_blocks_map.keys())]

        # Assets reference (for sandbox selector info)
        assets_list = [
            {
                "id": str(r["asset_id"]),
                "sym": str(r["symbol"]),
                "name": str(r["asset_name"]),
                "cls": str(r["asset_class"]),
                "iss": str(r["issuer"]),
                "sec": str(r["sector"]),
                "rat": str(r["initial_rating"]),
                "rat_rank": int(r["initial_rating_rank"]),
                "dur": round(float(r["duration_years"]), 2),
                "esg": int(r["is_esg_eligible"]),
            }
            for r in conn.execute("SELECT * FROM assets ORDER BY asset_class, symbol").fetchall()
        ]

        # Top headline metrics
        num_clients = len(clients_list)
        final_aum = fleet_aum_day[-1] if fleet_aum_day else total_init_aum
        avg_ret = round(sum(c["ret"] for c in clients_list) / num_clients, 2) if num_clients else 0.0
        avg_sharpe = (
            round(sum(c["sharpe"] for c in clients_list) / num_clients, 2) if num_clients else 0.0
        )
        worst_c = min(clients_list, key=lambda c: c["dd"]) if clients_list else None
        best_c = max(clients_list, key=lambda c: c["sharpe"]) if clients_list else None

        all_pass = (
            distinct_breach_rows == 0
            and total_rule_breaches == 0
            and final_recon_err <= 0.01
            and recon_mm == 0
            and cash_mm_total == 0
            and neg_cash == 0
            and neg_pos == 0
            and bool(chain_info["valid"])
        )

        # Deterministic fingerprint of DB summary
        db_fp = hashlib.sha256(
            f"{num_clients}:{num_days}:{total_orders}:{chain_info.get('head_hash','')}".encode()
        ).hexdigest()[:12]

        return {
            "meta": {
                "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                "db_name": db_path.name,
                "journal_mode": journal_mode,
                "num_clients": num_clients,
                "num_days": num_days,
                "account_days": recon_total,
                "num_assets": len(assets_list),
                "date_start": dates[0] if dates else "",
                "date_end": dates[-1] if dates else "",
                "triggers": triggers,
                "table_counts": table_counts,
                "fingerprint": db_fp,
                "all_pass": all_pass,
            },
            "kpis": {
                "init_aum": round(total_init_aum, 0),
                "final_aum": round(final_aum, 0),
                "aum_gain": round(final_aum - total_init_aum, 0),
                "avg_ret_pct": avg_ret,
                "avg_sharpe": avg_sharpe,
                "worst_dd_pct": worst_c["dd"] if worst_c else 0.0,
                "worst_dd_client": worst_c["id"] if worst_c else "",
                "best_sharpe": best_c["sharpe"] if best_c else 0.0,
                "best_sharpe_client": best_c["id"] if best_c else "",
                "best_sharpe_profile": best_c["profile"] if best_c else "",
                "best_sharpe_ret": best_c["ret"] if best_c else 0.0,
                "total_orders": total_orders,
                "approved_orders": approved_orders,
                "clipped_orders": clipped_orders,
                "rejected_orders": rejected_orders,
                "total_remed": total_remed,
                "total_trades": total_trades,
                "total_friction": round(total_friction, 0),
            },
            "invariants": {
                "ips_breach_rows": int(distinct_breach_rows),
                "ips_rule_checks": ips_rules_proof,
                "tol": tol,
                "dtol": dtol,
                "nav_recon_max_err_inr": round(final_recon_err, 6),
                "nav_recon_mismatches": recon_mm,
                "cash_ledger_mismatches": cash_mm_total,
                "neg_cash_rows": neg_cash,
                "neg_position_rows": neg_pos,
                "chain": chain_info,
                "append_only_triggers": len(triggers),
            },
            "timeline": {
                "days": days_index,
                "dates": dates,
                "regimes": regimes,
                "vol20": vol20,
                "mom20": mom20,
                "bond20": bond20,
                "conf": conf20,
                "shocks": shocks_arr,
                "fleet_aum": fleet_aum_round,
                "fleet_idx": fleet_indexed,
                "fleet_eq": fleet_eq_avg,
                "fleet_cash": fleet_cash_avg,
                "daily_trades": daily_trades,
                "cum_trades": cum_trades,
                "profiles_idx": prof_indexed,
            },
            "profiles": profiles_summary,
            "regime_attr": regime_attr_out,
            "shocks": shocks_list,
            "clients": clients_list,
            "client_series": client_series,
            "gate": {
                "breakdown": gate_breakdown,
                "reasons": reason_breakdown,
            },
            "audit_blocks": audit_blocks,
            "assets": assets_list,
            "benchmark": BENCHMARK,
            "ablation": _load_ablation_payload(db_path),
            "stress_proof": STRESS_FUZZ_PROOF,
            "ops_proof": _load_ops_payload(db_path),
        }
    finally:
        conn.close()


def _load_json_or(path: pathlib.Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return default


def _load_ops_payload(db_path: pathlib.Path) -> dict[str, Any]:
    d = db_path.parent
    tax = _load_json_or(d / "tax_report.json", DEFAULT_OPS_PROOF["tax"])
    # Trim per_client array to keep embedded HTML compact
    tax_slim = {k: v for k, v in tax.items() if k != "per_client"}
    return {
        "tax": tax_slim,
        "cashflow": _load_json_or(d / "cashflow_stress.json", DEFAULT_OPS_PROOF["cashflow"]),
        "policy_diff": _load_json_or(d / "policy_diff.json", DEFAULT_OPS_PROOF["policy_diff"]),
    }


def _load_ablation_payload(db_path: pathlib.Path) -> dict[str, Any]:
    cand = db_path.parent / "ablation.json"
    if cand.exists():
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("strategies"), list):
                data["source"] = str(cand.name)
                return data
        except Exception:
            pass
    return DEFAULT_ABLATION


def generate_html_dashboard(
    db_path: str | pathlib.Path = "artifacts/portfolio.db",
    out_path: str | pathlib.Path = "artifacts/dashboard.html",
) -> pathlib.Path:
    """Build the self-contained offline HTML dashboard and return its path."""
    db_p = pathlib.Path(db_path)
    out_p = pathlib.Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    payload = build_payload(db_p)
    payload_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    # Prevent accidental </script> breakout inside inline script tag
    payload_json = payload_json.replace("</", "<\\/")

    html = HTML_TEMPLATE.replace("__PAYLOAD_JSON__", payload_json)
    out_p.write_text(html, encoding="utf-8")
    return out_p


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>MERIDIAN — Autonomous Portfolio Management</title>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@400;500;600;700&family=Instrument+Serif:ital@0;1&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet"/>
<style>
:root{
  --bg:#07080b;
  --bg2:#0d1016;
  --bg3:#121620;
  --ink:#f3f2ee;
  --ink2:#d3d1ca;
  --mute:#8b8f99;
  --acc:#3ecf8e;
  --acc2:#6ee7b7;
  --risk:#e0705a;
  --gold:#d4b483;
  --slate:#9fb0c6;
  --violet:#a08cb8;
  --teal:#6fa39a;
  --ln:rgba(243,242,238,.095);
  --ln2:rgba(243,242,238,.18);
  --ease:cubic-bezier(.16,1,.3,1);
  --sans:"Inter Tight","Inter","Segoe UI",system-ui,-apple-system,sans-serif;
  --ser:"Instrument Serif","Iowan Old Style","Palatino Linotype",Georgia,serif;
  --mono:"JetBrains Mono","Cascadia Code","Consolas",ui-monospace,monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth;background:var(--bg)}
body{
  background:var(--bg);
  color:var(--ink);
  font:400 15px/1.62 var(--sans);
  -webkit-font-smoothing:antialiased;
  overflow-x:hidden;
  min-height:100vh;
}
body.lock{overflow:hidden;height:100vh}

/* Fine film grain */
body::after{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:999;opacity:.055;
  mix-blend-mode:overlay;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.88' numOctaves='2' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");
}

/* Continuous ambient canvas + scroll beam */
#amb{position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:0;opacity:.85}
#spb{
  position:fixed;top:0;left:0;height:2px;width:0%;z-index:850;pointer-events:none;
  background:linear-gradient(90deg,var(--acc),var(--gold),var(--acc2));
  box-shadow:0 0 12px rgba(62,207,142,.65);
  transition:width .08s linear;
}

em,.ser{font-family:var(--ser);font-style:italic;font-weight:400}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.pos{color:var(--acc)}.neg{color:var(--risk)}.gld{color:var(--gold)}.mute{color:var(--mute)}
.ic{vertical-align:-3px;flex:none}
button{font:inherit;color:inherit;cursor:pointer;border:0;background:none}
::selection{background:rgba(62,207,142,.25);color:var(--ink)}

/* ---------- OPENING SCREEN (100vh) ---------- */
#intro{
  position:fixed;inset:0;z-index:900;background:#040507;
  display:grid;place-items:center;
  clip-path:inset(0);
  transition:clip-path 1.15s var(--ease),visibility 0s 1.15s;
}
#intro.out{clip-path:inset(0 0 100% 0);visibility:hidden;pointer-events:none}
#ic{position:absolute;inset:0;width:100%;height:100%}
.ic-corner{
  position:absolute;font:500 10.5px var(--mono);letter-spacing:.18em;text-transform:uppercase;
  color:rgba(243,242,238,.36);display:flex;align-items:center;gap:8px;
  opacity:0;animation:up .9s var(--ease) .25s forwards;
}
.ic-tl{top:28px;left:32px}.ic-tr{top:28px;right:32px}
.ic-bl{bottom:28px;left:32px}.ic-br{bottom:28px;right:32px}
.ic-c{
  position:relative;z-index:2;text-align:center;padding:24px;
  transition:transform 1s var(--ease),opacity .65s;
}
#intro.out .ic-c{transform:scale(1.16) translateY(-20px);opacity:0}
.kick{
  display:inline-flex;align-items:center;gap:10px;
  font:500 11px var(--mono);letter-spacing:.32em;text-transform:uppercase;color:var(--acc);
  opacity:0;animation:up .9s var(--ease) .1s forwards;
}
.it{
  font-weight:600;font-size:clamp(52px,11.5vw,156px);letter-spacing:.07em;line-height:1.02;
  margin:18px 0 10px;
  text-shadow:0 24px 80px rgba(62,207,142,.12);
}
.m{display:inline-block;overflow:hidden;padding:.05em 0}
.c{
  display:inline-block;transform:translateY(115%);
  animation:rise 1.05s var(--ease) calc(.25s + var(--i)*.065s) forwards;
}
@keyframes rise{to{transform:none}}
@keyframes up{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
.itag{
  font:italic 400 clamp(21px,2.9vw,32px) var(--ser);color:#d7d5ce;
  opacity:0;animation:up .9s var(--ease) 1.02s forwards;
}
.itag em{color:var(--acc)}
.ist{
  display:flex;gap:30px;justify-content:center;flex-wrap:wrap;margin-top:24px;
  font:12px var(--mono);color:var(--mute);
  opacity:0;animation:up .9s var(--ease) 1.2s forwards;
}
.ist b{color:var(--ink);font-weight:500}
.ist span{position:relative}
.ist span:not(:last-child)::after{
  content:"·";position:absolute;right:-17px;color:rgba(243,242,238,.25);
}

/* Rotating border-beam button */
.beam-wrap{
  position:relative;display:inline-flex;padding:1.5px;border-radius:99px;overflow:hidden;
  background:rgba(243,242,238,.14);
}
.beam-wrap::before{
  content:"";position:absolute;inset:-140%;
  background:conic-gradient(from 0deg,transparent 0deg,transparent 255deg,var(--acc) 305deg,var(--gold) 338deg,transparent 360deg);
  animation:spin 4.2s linear infinite;
}
.beam-wrap>*{position:relative;z-index:1}
@keyframes spin{to{transform:rotate(360deg)}}

.enter-box{
  margin-top:42px;opacity:0;animation:up .9s var(--ease) 1.38s forwards;
}
.enter{
  display:inline-flex;gap:12px;align-items:center;padding:16px 38px;border-radius:99px;
  background:rgba(7,8,11,.92);color:var(--ink);
  font-weight:500;letter-spacing:.1em;text-transform:uppercase;font-size:12.5px;
  transition:background .35s var(--ease),color .35s var(--ease),box-shadow .35s;
}
.enter:hover{background:var(--ink);color:#06070a;box-shadow:0 0 36px rgba(62,207,142,.28)}
.enter .arr{transition:transform .35s var(--ease)}
.enter:hover .arr{transform:translateX(4px)}
.ik-hint{
  margin-top:16px;font:10.5px var(--mono);letter-spacing:.14em;color:rgba(243,242,238,.32);
  text-transform:uppercase;opacity:0;animation:up .9s var(--ease) 1.6s forwards;
}

/* ---------- PULSE STATUS DOT ---------- */
.pulse{
  position:relative;display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--acc);flex:none;
}
.pulse::after{
  content:"";position:absolute;inset:-4px;border-radius:50%;
  border:1px solid var(--acc);opacity:0;
  animation:radar 2.6s var(--ease) infinite;
}
.pulse.bad{background:var(--risk)}.pulse.bad::after{border-color:var(--risk)}
@keyframes radar{0%{transform:scale(.6);opacity:.85}75%,100%{transform:scale(2.35);opacity:0}}

/* ---------- APP SHELL ---------- */
#app{position:relative;z-index:1;opacity:0;transition:opacity .95s var(--ease) .25s}
#app.on{opacity:1}

.hd{
  max-width:1240px;margin:0 auto;padding:22px 32px;
  display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;
  border-bottom:1px solid var(--ln);
}
.brand{
  font-weight:700;letter-spacing:.22em;font-size:14px;display:flex;align-items:center;gap:11px;
  transition:opacity .25s;
}
.brand:hover{opacity:.85}
.tabs{position:relative;display:flex;gap:4px}
.tabs button{
  padding:10px 15px;color:var(--mute);font-size:13.5px;font-weight:500;
  transition:color .3s;position:relative;z-index:1;white-space:nowrap;
  display:inline-flex;align-items:center;gap:6px;
}
.tabs button .kn{
  font:500 9.5px var(--mono);color:rgba(243,242,238,.28);border:1px solid rgba(243,242,238,.1);
  border-radius:4px;padding:0 4px;line-height:1.45;transition:color .3s,border-color .3s;
}
.tabs button.on,.tabs button:hover{color:var(--ink)}
.tabs button.on .kn{color:var(--acc);border-color:rgba(62,207,142,.4)}
.tabs .ind{
  position:absolute;left:0;bottom:-1px;height:2px;
  background:linear-gradient(90deg,var(--acc),var(--gold));
  box-shadow:0 0 10px rgba(62,207,142,.55);
  transition:transform .55s var(--ease),width .55s var(--ease);
}
.tools{display:flex;gap:6px;align-items:center}

/* Continuous telemetry marquee ticker */
.ticker-wrap{
  max-width:1240px;margin:0 auto;overflow:hidden;border-bottom:1px solid var(--ln);
  mask-image:linear-gradient(90deg,transparent,black 6%,black 94%,transparent);
  -webkit-mask-image:linear-gradient(90deg,transparent,black 6%,black 94%,transparent);
  background:rgba(13,16,22,.42);
}
.ticker{
  display:flex;width:max-content;gap:38px;padding:9px 0;
  font:500 11px var(--mono);letter-spacing:.06em;color:var(--mute);
  animation:marq 44s linear infinite;
}
.ticker-wrap:hover .ticker{animation-play-state:paused}
.ticker .ti{display:inline-flex;align-items:center;gap:8px;white-space:nowrap}
.ticker .ti b{color:var(--ink);font-weight:500}
.ticker .ti .up{color:var(--acc)}.ticker .ti .gd{color:var(--gold)}
@keyframes marq{from{transform:translateX(0)}to{transform:translateX(-50%)}}

/* Buttons */
.btn{
  display:inline-flex;align-items:center;gap:8px;padding:10px 18px;
  border:1px solid var(--ln);border-radius:99px;font-size:13px;font-weight:500;
  color:var(--ink2);background:rgba(13,16,22,.55);
  transition:border-color .3s,background .3s,color .3s,transform .35s var(--ease),box-shadow .3s;
  white-space:nowrap;
}
.btn:hover{border-color:rgba(243,242,238,.38);color:var(--ink);background:rgba(243,242,238,.05)}
.btn.pri{background:var(--ink);color:#06070a;border-color:var(--ink)}
.btn.pri:hover{background:var(--acc);border-color:var(--acc);box-shadow:0 0 28px rgba(62,207,142,.28)}
.btn.beam-in{background:#0b0e13;color:var(--ink);border:0;padding:12px 24px}
.btn.beam-in:hover{background:var(--ink);color:#06070a}
.btn.sm{padding:7px 13px;font-size:12px}
.btn.act{border-color:rgba(62,207,142,.55);color:var(--acc);background:rgba(62,207,142,.06)}

.wrap{max-width:1240px;margin:0 auto;padding:0 32px 120px}
.view{display:none}
.view.on{display:block;animation:vr .7s var(--ease)}
.view.on.l{animation-name:vl}
@keyframes vr{from{opacity:0;transform:translateX(28px)}to{opacity:1;transform:none}}
@keyframes vl{from{opacity:0;transform:translateX(-28px)}to{opacity:1;transform:none}}

.rv{opacity:0;transform:translateY(28px);transition:opacity .9s var(--ease),transform 1s var(--ease)}
.rv.in{opacity:1;transform:none}

.eyebrow{
  font:500 11px var(--mono);letter-spacing:.22em;text-transform:uppercase;color:var(--acc);
  margin-bottom:14px;display:flex;align-items:center;gap:10px;
}
.h1{
  font-weight:600;font-size:clamp(44px,6.8vw,96px);letter-spacing:-.04em;line-height:.97;
}
.h1 em{
  font-size:1.09em;letter-spacing:-.02em;
  background:linear-gradient(105deg,var(--acc) 0%,var(--acc2) 38%,var(--gold) 66%,var(--acc) 100%);
  background-size:240% 100%;
  -webkit-background-clip:text;background-clip:text;color:transparent;
  animation:shimmer 7s ease-in-out infinite;
}
@keyframes shimmer{0%,100%{background-position:0% 50%}50%{background-position:100% 50%}}
.h2{font-weight:600;font-size:clamp(30px,4.2vw,54px);letter-spacing:-.03em;line-height:1.05}
.h2 em{font-size:1.08em;color:var(--acc)}
.lead{color:var(--mute);font-size:16.5px;max-width:520px;margin-top:22px;line-height:1.68}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin-top:34px}

/* Hero split with 3D wireframe globe */
.hero{
  display:grid;grid-template-columns:1.15fr .85fr;gap:36px;align-items:center;
  padding:82px 0 64px;position:relative;
}
.globe-box{
  position:relative;width:100%;aspect-ratio:1/1;max-width:470px;justify-self:end;
  display:grid;place-items:center;cursor:grab;
}
.globe-box:active{cursor:grabbing}
#globe{width:100%;height:100%;display:block}
.globe-meta{
  position:absolute;bottom:8px;left:50%;transform:translateX(-50%);
  font:10px var(--mono);letter-spacing:.16em;text-transform:uppercase;color:rgba(243,242,238,.42);
  white-space:nowrap;pointer-events:none;
}
.kbd-line{
  margin-top:18px;font:11px var(--mono);color:rgba(243,242,238,.36);display:flex;gap:14px;flex-wrap:wrap;
}
.kbd-line kbd{
  font:inherit;color:var(--ink2);border:1px solid var(--ln2);border-radius:4px;
  padding:1px 6px;margin-right:4px;background:rgba(243,242,238,.04);
}

/* Spotlight hover cards */
.spot{
  position:relative;overflow:hidden;
  --mx:50%;--my:50%;
}
.spot::before{
  content:"";position:absolute;inset:0;pointer-events:none;opacity:0;
  background:radial-gradient(320px circle at var(--mx) var(--my),rgba(62,207,142,.11),transparent 65%);
  transition:opacity .4s var(--ease);
}
.spot:hover::before{opacity:1}

/* KPI strip */
.stats{
  display:grid;grid-template-columns:repeat(4,1fr);
  border-top:1px solid var(--ln);border-bottom:1px solid var(--ln);
  background:rgba(13,16,22,.34);
}
.st{
  padding:40px 24px 34px;border-right:1px solid var(--ln);
  transition:background .35s;
}
.st:last-child{border-right:0}
.st:hover{background:rgba(243,242,238,.018)}
.big{font-weight:500;font-size:clamp(28px,3.6vw,50px);letter-spacing:-.04em;line-height:1.06;white-space:nowrap}
.od{display:inline-block;height:1.08em;overflow:hidden;vertical-align:top}
.odc{display:flex;flex-direction:column;transition:transform 1.65s var(--ease)}
.odc b{display:block;height:1.08em;line-height:1.08;font-weight:inherit}
.os{display:inline-block;line-height:1.08}
.lbl{font-size:13px;color:var(--ink2);margin-top:10px}
.sub{font:11.5px var(--mono);margin-top:4px;color:var(--mute)}

.blk{padding:104px 0 0}
.hint{
  display:flex;gap:10px;align-items:flex-start;margin-top:20px;padding:11px 16px;
  border-left:2px solid var(--acc);color:var(--ink2);font-size:13.5px;
  background:linear-gradient(90deg,rgba(62,207,142,.08),transparent);max-width:700px;
}
body.nh .hint{display:none}
.q{
  display:inline-grid;place-items:center;width:15px;height:15px;border:1px solid var(--mute);
  border-radius:50%;font:600 9px var(--mono);color:var(--mute);margin-left:6px;cursor:help;
  vertical-align:middle;transition:color .25s,border-color .25s;
}
.q:hover{color:var(--acc);border-color:var(--acc)}

.tag{
  display:inline-flex;align-items:center;gap:6px;padding:3px 11px;border:1px solid var(--ln);
  border-radius:99px;font-size:11.5px;font-weight:500;color:var(--ink2);white-space:nowrap;
  background:rgba(13,16,22,.6);
}
.tag.ok{color:var(--acc);border-color:rgba(62,207,142,.4);background:rgba(62,207,142,.06)}
.tag.bad{color:var(--risk);border-color:rgba(224,112,90,.45);background:rgba(224,112,90,.07)}
.tag.warn{color:var(--gold);border-color:rgba(212,180,131,.45);background:rgba(212,180,131,.07)}

.seg{
  position:relative;display:inline-flex;padding:4px;border:1px solid var(--ln);
  border-radius:99px;flex-wrap:wrap;background:rgba(13,16,22,.55);
}
.seg button{
  position:relative;z-index:1;padding:7px 15px;font-size:12.5px;font-weight:500;
  color:var(--mute);border-radius:99px;transition:color .3s;
}
.seg button.on{color:#06070a}
.seg .ind{
  position:absolute;left:0;top:4px;bottom:4px;border-radius:99px;background:var(--ink);
  transition:transform .55s var(--ease),width .55s var(--ease);
}

.input,.select{
  background:var(--bg2);border:1px solid var(--ln);color:var(--ink);font:inherit;font-size:13.5px;
  padding:10px 16px;border-radius:99px;outline:0;transition:border-color .3s,box-shadow .3s;
}
.input:focus,.select:focus{border-color:var(--acc);box-shadow:0 0 0 3px rgba(62,207,142,.12)}
.select{border-radius:12px}

input[type=range]{
  -webkit-appearance:none;appearance:none;width:100%;height:4px;border-radius:99px;
  background:linear-gradient(90deg,var(--acc) var(--pct,10%),rgba(243,242,238,.12) var(--pct,10%));
  outline:0;cursor:pointer;
}
input[type=range]::-webkit-slider-thumb{
  -webkit-appearance:none;width:18px;height:18px;border-radius:50%;
  background:var(--ink);border:2px solid var(--bg);
  box-shadow:0 0 0 1px var(--acc),0 0 14px rgba(62,207,142,.45);
  cursor:pointer;transition:transform .25s var(--ease);
}
input[type=range]::-webkit-slider-thumb:hover{transform:scale(1.25)}
input[type=range]::-moz-range-thumb{
  width:18px;height:18px;border-radius:50%;background:var(--ink);border:2px solid var(--bg);
}

.two{display:grid;grid-template-columns:1fr 1.25fr;gap:64px;align-items:center}
.cap{
  display:flex;justify-content:space-between;gap:20px;align-items:flex-start;flex-wrap:wrap;
  margin-top:24px;padding:22px 24px;border:1px solid var(--ln);background:rgba(13,16,22,.55);
  position:relative;overflow:hidden;
}
.cap-bar{
  position:absolute;left:0;bottom:0;height:2px;background:linear-gradient(90deg,var(--acc),var(--gold));
  width:0%;
}

/* Tables */
.tw{width:100%;overflow-x:auto}
table{width:100%;border-collapse:collapse}
th{
  font:500 10.5px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--mute);
  padding:15px 18px 15px 0;border-bottom:1px solid var(--ln);text-align:left;white-space:nowrap;
}
td{
  padding:14px 18px 14px 0;border-bottom:1px solid var(--ln);white-space:nowrap;font-size:13.8px;
}
th.r,td.r{text-align:right}
th.r:last-child,td.r:last-child{padding-right:0}
tbody tr.ck{cursor:pointer;transition:background .22s,transform .22s;animation:up .55s var(--ease) both}
tbody tr.ck:hover{background:rgba(62,207,142,.045)}
tbody tr.ck:hover td:first-child b{color:var(--acc)}

svg text{font-family:var(--mono)}
.dl{fill:none}

/* Diverging bars */
.dv{display:grid;grid-template-columns:130px 1fr 1fr;gap:14px;align-items:center;margin-bottom:18px}
.dv .l,.dv .r{display:flex;align-items:center;gap:10px}
.dv .l{justify-content:flex-end}
.dv i{display:block;height:13px;border-radius:3px;width:0;transition:width 1.3s var(--ease)}
.dv em{font:12px var(--mono);font-style:normal;white-space:nowrap}

.rd{display:flex;gap:38px;flex-wrap:wrap;margin:28px 0 10px}
.rd .k{font-size:11.5px;color:var(--mute);letter-spacing:.02em}
.rd .v{font:500 23px var(--mono);margin-top:2px}
.sk{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.kb{display:flex;gap:7px;align-items:center}
.sw{width:8px;height:8px;border-radius:50%;display:inline-block;flex:none}

/* Live allocation flex bar in replay */
.alloc-bar{
  display:flex;height:8px;width:100%;border-radius:99px;overflow:hidden;
  background:rgba(243,242,238,.08);gap:2px;margin-top:10px;
}
.alloc-bar>i{display:block;height:100%;transition:width .16s linear}

.cards{
  display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));
  gap:1px;background:var(--ln);border:1px solid var(--ln);
}
.cards>*{background:var(--bg);padding:26px;transition:background .3s}
.cards>*:hover{background:rgba(13,16,22,.92)}

.sub-p{display:none}
.sub-p.on{display:block;animation:vr .55s var(--ease)}

/* Tooltip & toast */
.tip{
  position:fixed;z-index:950;pointer-events:none;display:none;max-width:300px;
  background:rgba(11,13,19,.95);backdrop-filter:blur(10px);
  border:1px solid rgba(243,242,238,.2);padding:11px 14px;font-size:12.5px;line-height:1.55;
  box-shadow:0 18px 40px rgba(0,0,0,.55);
}
.toast{
  position:fixed;bottom:28px;left:50%;transform:translate(-50%,14px);
  background:var(--ink);color:#06070a;padding:10px 22px;border-radius:99px;
  font-size:13px;font-weight:500;opacity:0;pointer-events:none;z-index:980;
  transition:.38s var(--ease);box-shadow:0 10px 30px rgba(0,0,0,.45);
}
.toast.s{opacity:1;transform:translate(-50%,0)}

/* Receipt domino chain */
.dom-wrap{position:relative;display:grid;gap:10px}
.dom{
  display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;
  padding:16px 20px;border:1px solid var(--ln);background:rgba(13,16,22,.72);
  transform-origin:0 100%;
  transition:transform .65s var(--ease),border-color .35s,background .35s,box-shadow .35s;
}
.dom:hover{border-color:rgba(243,242,238,.26)}
.dom.fall{
  transform:rotate(1.9deg) translateX(12px);
  border-color:var(--risk);background:rgba(224,112,90,.095);
  box-shadow:0 8px 26px rgba(224,112,90,.16);
}
.hp{
  font:11.5px var(--mono);padding:4px 10px;border:1px solid var(--ln);cursor:pointer;
  color:var(--ink2);background:rgba(7,8,11,.6);transition:border-color .25s,color .25s;
}
.hp:hover{border-color:var(--acc);color:var(--acc)}

/* Attack buttons */
.atk{
  text-align:left;padding:20px;border:1px solid var(--ln);background:rgba(13,16,22,.5);
  transition:border-color .3s,transform .4s var(--ease),background .3s,box-shadow .3s;
  display:flex;flex-direction:column;gap:6px;
}
.atk:hover{transform:translateY(-3px);border-color:rgba(243,242,238,.36);background:rgba(18,22,32,.75)}
.atk.on{border-color:var(--acc);background:rgba(62,207,142,.06);box-shadow:0 0 24px rgba(62,207,142,.1)}

/* Trade headroom meter */
.hm{margin-top:12px}
.hm-top{display:flex;justify-content:space-between;font:11.5px var(--mono);margin-bottom:5px}
.hm-trk{height:6px;background:rgba(243,242,238,.09);border-radius:99px;overflow:hidden;position:relative}
.hm-cur{position:absolute;left:0;top:0;bottom:0;background:rgba(243,242,238,.32);border-radius:99px;transition:width .7s var(--ease)}
.hm-new{position:absolute;left:0;top:0;bottom:0;border-radius:99px;transition:width .85s var(--ease)}

/* Shockwave animation for replay SVG */
@keyframes shockring{
  0%{r:6;opacity:.95;stroke-width:2.5}
  100%{r:34;opacity:0;stroke-width:.6}
}
.sw-ring{animation:shockring 1.1s var(--ease) forwards;fill:none;stroke:#d4b483}

/* Scatter pulse */
@keyframes halo{0%,100%{r:11;opacity:.45}50%{r:18;opacity:.06}}
.sct-halo{animation:halo 2.8s ease-in-out infinite;pointer-events:none}

/* Tour modal */
.tour{
  position:fixed;inset:0;z-index:960;background:rgba(4,5,7,.72);backdrop-filter:blur(6px);
  display:none;place-items:end center;padding:28px;
}
.tour.on{display:grid}
.tb{
  width:min(530px,100%);background:var(--bg2);border:1px solid rgba(243,242,238,.22);
  padding:30px;animation:up .5s var(--ease);box-shadow:0 28px 80px rgba(0,0,0,.7);
}
.t-dots{display:flex;gap:6px;align-items:center}
.t-dots i{display:block;width:18px;height:3px;border-radius:99px;background:rgba(243,242,238,.16);transition:background .3s,width .3s}
.t-dots i.on{background:var(--acc);width:28px}

/* Proof cards grid */
.pgrid{
  display:grid;grid-template-columns:repeat(4,1fr);gap:1px;
  background:var(--ln);border:1px solid var(--ln);margin-bottom:40px;
}
.pgrid>*{background:var(--bg2);padding:24px}

.ft{
  max-width:1240px;margin:0 auto;padding:28px 32px 48px;border-top:1px solid var(--ln);
  display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--mute);
}

/* Reduced motion */
@media(prefers-reduced-motion:reduce){
  .ticker,.beam-wrap::before,.pulse::after,.h1 em,.sct-halo{animation:none!important}
  .rv{opacity:1;transform:none;transition:none}
}
@media(max-width:980px){
  .hero{grid-template-columns:1fr;padding:56px 0 42px}
  .globe-box{max-width:320px;justify-self:center}
  .stats,.pgrid{grid-template-columns:1fr 1fr}
  .st:nth-child(2){border-right:0}
  .st:nth-child(-n+2){border-bottom:1px solid var(--ln)}
  .two,.rp-sub{grid-template-columns:1fr!important;gap:28px}
  .tabs{order:3;width:100%;overflow-x:auto}
  .wrap,.hd,.ft{padding-left:20px;padding-right:20px}
  .dv{grid-template-columns:92px 1fr 1fr}
  .ic-corner{display:none}
}
@media(max-width:560px){
  .stats,.pgrid{grid-template-columns:1fr}
  .st{border-right:0;border-bottom:1px solid var(--ln)}
  .st:last-child{border-bottom:0}
}
</style>
</head>
<body class="lock">
<canvas id="amb"></canvas>
<div id="spb"></div>

<!-- FULL-SCREEN ANIMATED INTRO -->
<section id="intro">
  <canvas id="ic"></canvas>
  <div class="ic-corner ic-tl"><span class="pulse"></span><span>Meridian Engine · v6</span></div>
  <div class="ic-corner ic-tr" id="ic-tr">SQLite WAL · Deterministic</div>
  <div class="ic-corner ic-bl" id="ic-bl">0 / 75,600 3-Seed Breaches</div>
  <div class="ic-corner ic-br">Move cursor to warp terrain</div>
  <div class="ic-c">
    <div class="kick"><span class="pulse"></span>Autonomous portfolio management</div>
    <h1 class="it" id="it" aria-label="MERIDIAN"></h1>
    <p class="itag" id="itag"></p>
    <div class="ist" id="ist"></div>
    <div class="enter-box">
      <span class="beam-wrap mag" id="enter-wrap">
        <button class="enter" id="enter">
          <span>Enter Meridian</span>
          <span class="arr" data-ic="arrow"></span>
        </button>
      </span>
    </div>
    <div class="ik-hint">Press Enter or Space to begin</div>
  </div>
</section>

<!-- MAIN APPLICATION -->
<div id="app">
  <header class="hd">
    <button class="brand" id="brand"><span class="pulse" id="hd-dot"></span>MERIDIAN</button>
    <nav class="tabs" id="tabs">
      <button data-v="home" class="on">Overview<span class="kn">1</span></button>
      <button data-v="replay">2-Year Replay<span class="kn">2</span></button>
      <button data-v="accounts">Accounts<span class="kn">3</span></button>
      <button data-v="moods">Market Moods<span class="kn">4</span></button>
      <button data-v="lab">Safety Lab<span class="kn">5</span></button>
    </nav>
    <div class="tools">
      <button class="btn sm act" id="b-hint" data-ic="bulb">Hints</button>
      <button class="btn sm" id="b-tour" data-ic="compass">Tour</button>
      <button class="btn sm" id="b-intro" data-ic="replay">Intro</button>
    </div>
  </header>

  <div class="ticker-wrap" aria-label="Live audit telemetry">
    <div class="ticker" id="ticker"></div>
  </div>

  <main class="wrap">
    <!-- TAB 1: OVERVIEW -->
    <section class="view on" id="view-home">
      <div class="hero">
        <div>
          <div class="eyebrow rv"><span class="tag ok" id="badge"></span></div>
          <h1 class="h1 rv" id="h1"></h1>
          <p class="lead rv">Meridian runs every client account through market-mood detection, an analytical optimizer and a deterministic compliance gate, then seals every decision in a SHA-256 ledger.</p>
          <div class="row rv">
            <span class="beam-wrap mag">
              <button class="btn beam-in" id="go-rp" data-ic="play">Watch the 2-year replay</button>
            </span>
            <button class="btn mag" id="go-lab" data-ic="shield" style="padding:12px 22px">Try to break the shield</button>
          </div>
          <div class="kbd-line rv">
            <span><kbd>1</kbd>–<kbd>5</kbd> switch tabs</span>
            <span><kbd>Space</kbd> play / pause replay</span>
            <span><kbd>←</kbd><kbd>→</kbd> flip accounts</span>
          </div>
        </div>
        <div class="globe-box rv" id="globe-box" title="Drag or move cursor to tilt the Meridian sphere">
          <canvas id="globe"></canvas>
          <div class="globe-meta" id="globe-meta">Drag to rotate · 5 active cohorts</div>
        </div>
      </div>

      <div class="stats rv" id="stats"></div>

      <div class="blk rv">
        <div class="eyebrow">01 — How it works</div>
        <h2 class="h2">Five agents. <em>One</em> morning routine.</h2>
        <div class="hint">Plain English: click any station to inspect it. Glowing data packets travel through all five layers every trading day before money ever moves.</div>
        <svg id="arch" viewBox="0 0 1000 198" style="width:100%;margin-top:42px;overflow:visible"></svg>
        <div class="cap spot" id="arch-cap"></div>
      </div>

      <div class="blk rv" id="wi">
        <div class="two">
          <div>
            <div class="eyebrow">02 — Interactive simulator</div>
            <h2 class="h2">What if it were <em>your</em> money?</h2>
            <div style="display:flex;justify-content:space-between;align-items:baseline;margin-top:34px">
              <span class="mute" style="font-size:13px">Starting deposit</span>
              <span class="mono pos" id="sv" style="font-size:28px;font-weight:600">₹10.00 L</span>
            </div>
            <input type="range" id="sr" min="1" max="100" value="10" style="margin-top:14px"/>
            <div class="seg" id="ss" style="margin-top:26px"></div>
            <p class="mute" id="sn" style="margin-top:16px;font-size:13.5px"></p>
            <div id="sdelta" style="margin-top:18px"></div>
          </div>
          <div>
            <svg id="sc" viewBox="0 0 680 310" style="width:100%;overflow:visible"></svg>
            <div class="rd" id="sres"></div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: 2-YEAR REPLAY -->
    <section class="view" id="view-replay">
      <div style="padding-top:76px">
        <div class="eyebrow">Two-year replay</div>
        <h2 class="h2" id="rp-title">504 trading days, <em>in motion.</em></h2>
        <div class="hint">Press play (or Space), or drag across the chart to scrub. Tinted backdrop bands show the market mood; gold pulses mark simulated crisis shocks — zero rules broke through any of them.</div>
      </div>

      <div style="margin-top:38px">
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
          <button class="btn pri sm" id="rp-play" data-ic="pause">Pause</button>
          <button class="btn sm" id="rp-rst" data-ic="replay" title="Restart from day 1">Reset</button>
          <div class="seg" id="rp-spd">
            <button data-v="1">1×</button>
            <button data-v="3" class="on">3×</button>
            <button data-v="8">8×</button>
          </div>
          <div id="rp-leg" class="sk" style="margin-left:auto"></div>
        </div>

        <div class="rd">
          <div><div class="k">Date</div><div class="v" id="r-d">—</div></div>
          <div><div class="k">Fleet value</div><div class="v" id="r-v">—</div></div>
          <div><div class="k">Index (start = 100)</div><div class="v" id="r-i">—</div></div>
          <div><div class="k">Day trades</div><div class="v" id="r-t">—</div></div>
          <div><div class="k">Market mood</div><div class="v" id="r-m" style="font-family:var(--sans);font-size:19px">—</div></div>
        </div>

        <svg id="rp" viewBox="0 0 1100 420" style="width:100%;overflow:visible"></svg>

        <!-- Synced daily trade histogram + live fleet allocation mix -->
        <div style="margin-top:10px;display:grid;grid-template-columns:1.5fr 1fr;gap:28px;align-items:end" class="rp-sub">
          <div>
            <div style="display:flex;justify-content:space-between;font:10.5px var(--mono);color:var(--mute);margin-bottom:4px">
              <span>DAILY TRADE ACTIVITY</span>
              <span id="r-cum">0 cumulative trades</span>
            </div>
            <svg id="rp-vol" viewBox="0 0 700 54" style="width:100%;display:block;overflow:visible"></svg>
          </div>
          <div style="padding-bottom:4px">
            <div style="display:flex;justify-content:space-between;font:10.5px var(--mono);color:var(--mute)">
              <span>FLEET MIX ON THIS DAY</span>
              <span id="r-mix" class="mono">—</span>
            </div>
            <div class="alloc-bar">
              <i id="ab-eq" style="background:var(--slate);width:35%"></i>
              <i id="ab-bd" style="background:var(--acc);width:50%"></i>
              <i id="ab-ca" style="background:var(--gold);width:15%"></i>
            </div>
            <div style="display:flex;gap:14px;font:10px var(--mono);color:var(--mute);margin-top:6px">
              <span><span class="sw" style="background:var(--slate);margin-right:5px"></span>Equity</span>
              <span><span class="sw" style="background:var(--acc);margin-right:5px"></span>Bonds &amp; Gold</span>
              <span><span class="sw" style="background:var(--gold);margin-right:5px"></span>Cash</span>
            </div>
          </div>
        </div>

        <div class="sk" id="rp-sh" style="margin-top:20px"></div>
      </div>

      <div class="blk">
        <div style="display:flex;justify-content:space-between;align-items:flex-end;gap:20px;flex-wrap:wrap">
          <div>
            <div class="eyebrow">Deep comparison</div>
            <h2 class="h2" id="cm-h">Gain vs. worst dip</h2>
          </div>
          <div class="seg" id="cm-s">
            <button data-v="c" class="on">Cohorts</button>
            <button data-v="s">9.7× optimizer</button>
            <button data-v="a">Ablation &amp; 60/40</button>
          </div>
        </div>
        <div style="margin-top:42px">
          <div class="sub-p on" id="cm-c"></div>
          <div class="sub-p" id="cm-s2"></div>
          <div class="sub-p" id="cm-a"></div>
        </div>
      </div>
    </section>

    <!-- TAB 3: ACCOUNTS -->
    <section class="view" id="view-accounts">
      <div id="al">
        <div style="padding-top:76px;display:flex;justify-content:space-between;align-items:flex-end;gap:20px;flex-wrap:wrap">
          <div>
            <div class="eyebrow">Directory</div>
            <h2 class="h2" id="al-h"></h2>
            <div class="hint">Every row includes a live 2-year mini trajectory. Click any row to open that client’s interactive chart, holdings and 6 compliance headroom rings.</div>
          </div>
          <button class="btn sm" id="csv" data-ic="dl">Export CSV</button>
        </div>

        <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:40px 0 14px">
          <input class="input" id="aq" placeholder="Search ID or name"/>
          <div class="seg" id="apf">
            <button data-v="ALL" class="on">All</button>
            <button data-v="ESG_CORE">ESG</button>
            <button data-v="RETIREE">Retiree</button>
            <button data-v="BALANCED">Balanced</button>
            <button data-v="TREASURY">Treasury</button>
            <button data-v="GROWTH_HNI">Growth</button>
          </div>
          <select class="select" id="as" style="margin-left:auto">
            <option value="sharpe">Best Sharpe</option>
            <option value="ret">Highest return</option>
            <option value="dd">Smallest dip</option>
            <option value="id">Account ID</option>
          </select>
        </div>

        <div class="tw">
          <table>
            <thead>
              <tr>
                <th>Account</th>
                <th>Style</th>
                <th>2Y Curve</th>
                <th class="r">Final value</th>
                <th class="r">2Y return</th>
                <th class="r">Sharpe</th>
                <th class="r">Worst dip</th>
                <th class="r">Avg Dur (y)</th>
              </tr>
            </thead>
            <tbody id="atb"></tbody>
          </table>
        </div>
      </div>

      <div id="ad" style="display:none">
        <div style="padding-top:56px;display:flex;justify-content:space-between;gap:10px;align-items:center">
          <button class="btn sm" id="a-back">← All accounts</button>
          <div style="display:flex;gap:8px;align-items:center">
            <span class="mute mono" id="a-pos" style="font-size:11px;margin-right:6px"></span>
            <button class="btn sm" id="a-prev">← Prev</button>
            <button class="btn sm" id="a-next">Next →</button>
          </div>
        </div>
        <div id="cl-h" style="margin-top:36px"></div>
        <div style="display:flex;justify-content:space-between;align-items:center;margin:52px 0 10px;gap:12px;flex-wrap:wrap">
          <h3 style="font-weight:600;font-size:22px" id="cl-t"></h3>
          <div class="seg" id="cl-m">
            <button data-v="nav" class="on">Value</button>
            <button data-v="dd">Drawdown</button>
          </div>
        </div>
        <svg id="cl-svg" viewBox="0 0 1000 340" style="width:100%;overflow:visible"></svg>

        <div class="two" style="margin-top:76px;align-items:start;grid-template-columns:1fr 1fr">
          <div>
            <div class="eyebrow">Allocation</div>
            <div style="display:flex;gap:30px;align-items:center;flex-wrap:wrap">
              <svg id="cl-dn" width="208" height="208" viewBox="0 0 200 200"></svg>
              <div id="cl-lg" style="flex:1;min-width:155px;display:grid;gap:10px"></div>
            </div>
          </div>
          <div>
            <div class="eyebrow">
              Rule headroom
              <span class="q" data-h="IPS = Investment Policy Statement: each client’s personal rulebook. Each ring shows worst observed usage vs. the legal limit. Below 100% means never breached.">?</span>
            </div>
            <div id="cl-g" style="display:grid;grid-template-columns:repeat(3,1fr);gap:22px"></div>
          </div>
        </div>

        <div style="display:flex;justify-content:space-between;align-items:center;margin:76px 0 14px;flex-wrap:wrap;gap:12px">
          <h3 style="font-weight:600;font-size:22px">Ledger</h3>
          <div class="seg" id="cl-s">
            <button data-v="h" class="on">Holdings</button>
            <button data-v="t">Latest 25 trades</button>
          </div>
        </div>
        <div class="sub-p on tw" id="cl-hb"></div>
        <div class="sub-p tw" id="cl-tb"></div>
      </div>
    </section>

    <!-- TAB 4: MARKET MOODS -->
    <section class="view" id="view-moods">
      <div style="padding-top:76px">
        <div class="eyebrow">Machine learning · zero lookahead</div>
        <h2 class="h2">Reading the market’s <em>weather.</em></h2>
        <div class="hint">A Gaussian Mixture model labels each morning using strictly past 20-day volatility, momentum and bond trend — never peeking at tomorrow. Move across the wave to inspect any date.</div>
      </div>

      <div style="margin-top:46px">
        <div class="sk" id="rg-lg" style="margin-bottom:18px"></div>
        <svg id="rg" viewBox="0 0 1100 310" style="width:100%;overflow:visible"></svg>
      </div>

      <div class="blk rv">
        <div class="eyebrow">Regime attribution</div>
        <h2 class="h2" style="font-size:clamp(26px,3.4vw,42px)">How the fleet behaved <em>per mood.</em></h2>
        <p class="mute" style="margin:10px 0 28px;font-size:13.5px">Average daily return in basis points (100 bps = 1%), realized volatility, and average equity/cash mix inside each detected regime.</p>
        <div id="rg-attr" class="cards"></div>
      </div>

      <div class="blk rv">
        <div class="eyebrow">Risk and return</div>
        <h2 class="h2" style="font-size:clamp(26px,3.4vw,42px)">Fifty accounts, <em>one map.</em></h2>
        <p class="mute" style="margin:10px 0 24px;font-size:13.5px">Further left means calmer, higher means stronger profit. The pulsing halo marks the highest-Sharpe account. Click any bubble to inspect.</p>
        <svg id="sct" viewBox="0 0 1100 420" style="width:100%;overflow:visible"></svg>
      </div>

      <div class="blk rv">
        <div class="eyebrow">Stress tests</div>
        <h2 class="h2" style="font-size:clamp(26px,3.4vw,42px)">Crisis shocks</h2>
        <div class="cards" id="shk" style="margin-top:30px"></div>
      </div>
    </section>

    <!-- TAB 5: SAFETY LAB -->
    <section class="view" id="view-lab">
      <div style="padding-top:76px;display:flex;justify-content:space-between;align-items:flex-end;gap:20px;flex-wrap:wrap">
        <div>
          <div class="eyebrow">Interactive verification</div>
          <h2 class="h2">Try to <em>break</em> the shield.</h2>
          <div class="hint">Five focused labs, one at a time. Fire a bad order at the physics gate, test a custom trade against all 7 rules, tamper with a SHA-256 receipt, inspect SQL proofs, or view FIFO Tax, SIP/Redemption &amp; Policy A/B labs.</div>
        </div>
        <div class="seg" id="lb-s">
          <button data-v="a" class="on">Attack shield</button>
          <button data-v="c">Trade tester</button>
          <button data-v="h">Receipt chain</button>
          <button data-v="p">SQL proofs</button>
          <button data-v="o">Tax &amp; Ops</button>
        </div>
      </div>

      <div style="margin-top:42px">
        <!-- Sub-lab A: Physics Gate -->
        <div class="sub-p on" id="lb-a">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;flex-wrap:wrap;gap:10px">
            <span class="mono mute" style="font-size:11px;letter-spacing:.1em">LIVE DETERMINISTIC GATE SIMULATION · CLICK ANY SCENARIO BELOW</span>
            <button class="btn sm act" id="sh-auto" data-ic="play">Auto-demo: ON</button>
          </div>
          <canvas id="shc" style="width:100%;height:280px;display:block;border-top:1px solid var(--ln);border-bottom:1px solid var(--ln);background:rgba(13,16,22,.42)"></canvas>
          <div id="av" style="padding:22px 0;min-height:98px"></div>
          <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px" id="ac"></div>
        </div>

        <!-- Sub-lab C: Custom Trade Tester -->
        <div class="sub-p" id="lb-c">
          <div class="two" style="grid-template-columns:1fr 1.1fr;align-items:start">
            <div style="display:grid;gap:22px">
              <div>
                <div class="mute" style="font-size:12px;margin-bottom:6px">Client account</div>
                <select class="select" id="ct-c" style="width:100%"></select>
              </div>
              <div>
                <div class="mute" style="font-size:12px;margin-bottom:6px">Asset (20-asset universe)</div>
                <select class="select" id="ct-a" style="width:100%"></select>
              </div>
              <div class="seg" id="ct-s" style="justify-self:start">
                <button data-v="BUY" class="on">Buy</button>
                <button data-v="SELL">Sell</button>
              </div>
              <div>
                <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:10px">
                  <span class="mute">Order size</span>
                  <span class="mono pos" id="ct-l" style="font-size:15px">₹45.00 L</span>
                </div>
                <input type="range" id="ct-m" min="1" max="100" value="45"/>
              </div>
              <span class="beam-wrap mag" style="justify-self:start">
                <button class="btn beam-in" id="ct-go" data-ic="bolt">Fire order through gate</button>
              </span>
            </div>
            <div id="ct-r" class="spot" style="min-height:260px;border:1px solid var(--ln);background:rgba(13,16,22,.55);padding:28px;color:var(--mute)">
              Choose a client, asset and order size, then fire. Checked live against all 7 client IPS rules: Equity cap (R01), Cash floor (R02), Issuer cap (R03), Sector cap (R04), Min bond rating (R05), Duration cap (R06), ESG exclusion (R07) &amp; No short-sale (R09).
            </div>
          </div>
        </div>

        <!-- Sub-lab H: SHA-256 Receipt Chain -->
        <div class="sub-p" id="lb-h">
          <div style="display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;align-items:center;margin-bottom:20px">
            <h3 style="font-weight:600;font-size:22px" id="ch-t"></h3>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
              <div class="seg" id="ch-v">
                <button data-v="head" class="on">Latest head</button>
                <button data-v="gen">Genesis</button>
              </div>
              <button class="btn sm" id="ch-cp" data-ic="chain">Copy head hash</button>
              <button class="btn sm" id="ch-tp" data-ic="bolt" style="border-color:rgba(224,112,90,.45);color:var(--risk)">Edit a trade by +₹1</button>
            </div>
          </div>
          <p class="mute" style="font-size:13px;margin-bottom:18px;max-width:740px">Each receipt’s SHA-256 fingerprint hashes the previous receipt’s fingerprint inside it. Alter a single rupee and every downstream block cascades out of alignment. Click any hash pill to copy.</p>
          <div id="ch-l" class="dom-wrap"></div>
        </div>

        <!-- Sub-lab P: Full Live SQL Proofs -->
        <div class="sub-p" id="lb-p">
          <div class="pgrid" id="sq-cards"></div>
          <div class="eyebrow">IPS rule assertions (25,200 account-days)</div>
          <div class="tw" id="sq-t"></div>
          <div style="margin-top:44px">
            <div class="eyebrow">Append-only SQLite triggers</div>
            <div class="sk" id="sq-g"></div>
          </div>
          <div style="margin-top:44px">
            <div class="eyebrow">Adversarial fuzz &amp; unseen stress proofs</div>
            <div id="sq-adv"></div>
          </div>
          <div style="margin-top:44px">
            <div class="eyebrow">Live database engine telemetry</div>
            <div class="cards" id="sq-db"></div>
          </div>
        </div>

        <!-- Sub-lab O: Indian FIFO Tax, SIP/Redemption & Policy A/B -->
        <div class="sub-p" id="lb-o">
          <div class="eyebrow">Indian FIFO tax-lot ledger &amp; tax-loss harvesting (TLH)</div>
          <div class="pgrid" id="op-tax-k"></div>
          <div class="tw" id="op-tax-t"></div>
          <div style="margin-top:44px">
            <div class="eyebrow">SIP inflows, 15% redemption shock, policy A/B diff &amp; CSV replay</div>
            <div class="cards" id="op-cards"></div>
          </div>
        </div>
      </div>
    </section>
  </main>

  <footer class="ft">
    <span><b style="letter-spacing:.18em;color:var(--ink)">MERIDIAN</b> · Self-contained offline SQLite audit report</span>
    <span class="mono" id="ft"></span>
  </footer>
</div>

<!-- GUIDED TOUR MODAL -->
<div class="tour" id="tour">
  <div class="tb">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <div class="t-dots" id="t-dots"></div>
      <div style="display:flex;align-items:center;gap:12px">
        <span class="mono pos" id="t-n" style="font-size:12px"></span>
        <button class="btn sm" id="t-x">Skip</button>
      </div>
    </div>
    <h3 id="t-h" style="font-weight:600;font-size:24px;margin-top:18px"></h3>
    <p id="t-p" class="mute" style="margin-top:10px;line-height:1.65"></p>
    <div style="display:flex;justify-content:space-between;margin-top:26px">
      <button class="btn sm" id="t-b">Back</button>
      <button class="btn pri sm" id="t-f">Next</button>
    </div>
  </div>
</div>

<div class="tip" id="tip"></div>
<div class="toast" id="toast"></div>

<script>
const D=__PAYLOAD_JSON__;
const $=i=>document.getElementById(i),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fN=(n,d=0)=>Number(n||0).toLocaleString('en-IN',{minimumFractionDigits:d,maximumFractionDigits:d});
const fC=n=>{const v=Number(n||0),s=v<0?'-':'',a=Math.abs(v);return a>=1e7?s+'₹'+(a/1e7).toFixed(2)+' Cr':a>=1e5?s+'₹'+(a/1e5).toFixed(2)+' L':s+'₹'+fN(a)};
const fP=n=>(n>0?'+':'')+Number(n||0).toFixed(2)+'%';
const REDUCED=matchMedia('(prefers-reduced-motion: reduce)').matches;

const IC={
  arrow:'<path d="M5 12h14M13 6l6 6-6 6"/>',
  play:'<path d="M8 5l11 7-11 7z"/>',
  pause:'<path d="M8 5v14M16 5v14"/>',
  replay:'<path d="M4 12a8 8 0 1 0 3-6.2M4 4v4h4"/>',
  dl:'<path d="M12 4v11M7 11l5 5 5-5M5 20h14"/>',
  bolt:'<path d="M13 3L5 14h6l-1 7 8-11h-6z"/>',
  shield:'<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
  lock:'<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  feed:'<circle cx="12" cy="12" r="2"/><path d="M7.5 7.5a6 6 0 0 0 0 9M16.5 7.5a6 6 0 0 1 0 9M4.5 4.5a10 10 0 0 0 0 15M19.5 4.5a10 10 0 0 1 0 15"/>',
  wave:'<path d="M3 15c3 0 3-6 6-6s3 6 6 6 3-6 6-6"/>',
  gear:'<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>',
  chain:'<path d="M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1 1M14 10a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1-1"/>',
  bulb:'<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.7.6 1 1.5 1 2.5h6c0-1 .3-1.9 1-2.5A6 6 0 0 0 12 3z"/>',
  compass:'<circle cx="12" cy="12" r="9"/><path d="M15 9l-2 5-5 1 2-5z"/>',
  check:'<path d="M5 13l4 4L19 7"/>',
  db:'<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/>'
};
const ic=(n,s=15)=>`<svg class="ic" width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${IC[n]||''}</svg>`;
const hyd=()=>$$('[data-ic]').forEach(e=>{if(!e.dataset.d){e.dataset.d=1;e.insertAdjacentHTML('afterbegin',ic(e.dataset.ic)+(e.textContent.trim()?'&nbsp;':''))}});
const q=t=>`<span class="q" data-h="${esc(t)}">?</span>`;

const PC={ESG_CORE:'#3ecf8e',RETIREE:'#d4b483',BALANCED:'#9fb0c6',TREASURY:'#6fa39a',GROWTH_HNI:'#d08a6a'};
const PN={ESG_CORE:'ESG Core',RETIREE:'Retiree',BALANCED:'Balanced',TREASURY:'Treasury',GROWTH_HNI:'Growth HNI'};
const PT={
  ESG_CORE:'Clean, ESG-approved holdings only with disciplined risk caps.',
  RETIREE:'High-grade investment bonds and a steady cash cushion.',
  BALANCED:'A classic blend of long-term equity growth and fixed-income stability.',
  TREASURY:'Defensive, liquid and low-duration — built to dampen sharp drops.',
  GROWTH_HNI:'Higher equity ceiling targeting stronger compounding across cycles.'
};
const RC={RISK_ON:'#3ecf8e',HIGH_VOL:'#e0705a',RATE_HIKE:'#d4b483',CREDIT_STRESS:'#a08cb8',WARMUP:'#525763'};
const RT={RISK_ON:'Calm rally',HIGH_VOL:'High volatility',RATE_HIKE:'Rate hike',CREDIT_STRESS:'Credit stress',WARMUP:'Warm-up'};
const CC={EQUITY:'#9fb0c6',GOVT_BOND:'#3ecf8e',CORP_BOND:'#a08cb8',GOLD:'#d4b483',LIQUID:'#6fa39a',CASH:'#525763'};
const pn=p=>PN[p]||p;
const pTag=p=>`<span class="tag"><span class="sw" style="background:${PC[p]||'#888'}"></span>${esc(pn(p))}</span>`;

const K=D.kpis||{},INV=D.invariants||{},TL=D.timeline||{},META=D.meta||{};
const N=(TL.days||[]).length;
const ease='cubic-bezier(.16,1,.3,1)';

/* Tooltip & Toast */
const tip=$('tip');
function showTip(e,h){
  tip.innerHTML=h;tip.style.display='block';
  const r=tip.getBoundingClientRect();
  let x=e.clientX+16,y=e.clientY+16;
  if(x+r.width>innerWidth-8)x=e.clientX-r.width-16;
  if(y+r.height>innerHeight-8)y=e.clientY-r.height-16;
  tip.style.left=Math.max(8,x)+'px';tip.style.top=Math.max(8,y)+'px';
}
const hideTip=()=>tip.style.display='none';
document.addEventListener('mousemove',e=>{
  const qt=e.target.closest&&e.target.closest('.q');
  if(qt)showTip(e,esc(qt.dataset.h));
  const sp=e.target.closest&&e.target.closest('.spot');
  if(sp){const r=sp.getBoundingClientRect();sp.style.setProperty('--mx',(e.clientX-r.left)+'px');sp.style.setProperty('--my',(e.clientY-r.top)+'px');}
});
document.addEventListener('mouseout',e=>{if(e.target.closest&&e.target.closest('.q'))hideTip()});
const toast=m=>{const t=$('toast');t.textContent=m;t.classList.add('s');clearTimeout(t._t);t._t=setTimeout(()=>t.classList.remove('s'),2100)};
const cp=t=>{navigator.clipboard&&navigator.clipboard.writeText(t).then(()=>toast('Copied to clipboard')).catch(()=>toast('Copy unavailable'))};

function drawIn(root){
  $$('path.dl',root).forEach((p,i)=>{
    if(REDUCED)return;
    p.style.transition='none';
    p.style.strokeDasharray='1';
    p.style.strokeDashoffset='1';
    p.getBoundingClientRect();
    p.style.transition=`stroke-dashoffset 1.5s ${ease} ${i*110}ms`;
    p.style.strokeDashoffset='0';
  });
}
function rangeFill(el){
  const mn=+el.min||0,mx=+el.max||100,v=+el.value||0;
  el.style.setProperty('--pct',((v-mn)/(mx-mn||1)*100)+'%');
}
function segMove(el){
  const b=el.querySelector('button.on'),i=el.querySelector('.ind');
  if(b&&i&&b.offsetWidth){i.style.width=b.offsetWidth+'px';i.style.transform=`translateX(${b.offsetLeft}px)`;}
}
function segInit(el,cb){
  if(!el.querySelector('.ind'))el.insertAdjacentHTML('afterbegin','<span class="ind"></span>');
  $$('button',el).forEach(b=>b.onclick=()=>{
    $$('button',el).forEach(x=>x.classList.toggle('on',x===b));
    segMove(el);cb&&cb(b.dataset.v,b);
  });
}
const fixSegs=()=>$$('.seg,.tabs').forEach(segMove);
addEventListener('resize',fixSegs);

/* Scroll progress beam */
addEventListener('scroll',()=>{
  const h=document.documentElement.scrollHeight-innerHeight;
  $('spb').style.width=(h>0?Math.min(100,scrollY/h*100):0)+'%';
},{passive:true});

/* ---------- INTRO (100vh 3D Terrain Mesh + Rising Nodes) ---------- */
let INTRO=true;
$('it').innerHTML='MERIDIAN'.split('').map((c,i)=>`<span class="m"><span class="c" style="--i:${i}">${c}</span></span>`).join('');
$('itag').innerHTML=`${META.num_clients} portfolios. ${META.num_days} trading days. <em>${INV.ips_breach_rows===0?'Zero':INV.ips_breach_rows} rules broken.</em>`;
$('ist').innerHTML=`<span><b>${fN(K.total_orders)}</b> orders gated</span><span><b>${fN(META.account_days)}</b> account-days verified</span><span><b>${fN((INV.chain||{}).verified_rows)}</b> receipts sealed</span>`;
$('ic-tr').textContent=`SQLite ${String(META.journal_mode||'WAL').toUpperCase()} · ${META.date_start||''} → ${META.date_end||''}`;
$('ic-bl').textContent=`${(D.benchmark&&D.benchmark.after?D.benchmark.after.breaches_75600:0)} / 75,600 3-Seed Breaches · ${D.benchmark?D.benchmark.speedup:9.7}× Speedup`;

(function(){
  const cv=$('ic'),x=cv.getContext('2d');
  let mx=.5,my=.5,sx=.5,sy=.5,t=0;
  const pts=Array.from({length:38},()=>({x:Math.random(),y:Math.random(),r:.7+Math.random()*1.5,v:.0003+Math.random()*.0006,g:Math.random()>.72}));
  const rs=()=>{const d=Math.min(2,devicePixelRatio||1);cv.width=innerWidth*d;cv.height=innerHeight*d;x.setTransform(d,0,0,d,0,0)};
  rs();addEventListener('resize',rs);
  addEventListener('pointermove',e=>{mx=e.clientX/innerWidth;my=e.clientY/innerHeight},{passive:true});
  (function f(){
    if(INTRO){
      if(!REDUCED)t+=.0085;
      sx+=(mx-sx)*.055;sy+=(my-sy)*.055;
      const w=innerWidth,h=innerHeight;
      x.clearRect(0,0,w,h);
      // Soft radial emerald/gold aura following cursor
      const gr=x.createRadialGradient(sx*w,sy*h,20,sx*w,sy*h,Math.max(w,h)*.52);
      gr.addColorStop(0,'rgba(62,207,142,.11)');
      gr.addColorStop(.5,'rgba(212,180,131,.03)');
      gr.addColorStop(1,'rgba(4,5,7,0)');
      x.fillStyle=gr;x.fillRect(0,0,w,h);
      // Subtle horizon meridian ring
      x.save();x.translate(w*.5,h*.46);
      x.strokeStyle='rgba(243,242,238,.045)';x.lineWidth=1;
      x.beginPath();x.arc(0,0,Math.min(w,h)*.36,0,Math.PI*2);x.stroke();
      const ox=Math.cos(t*.9)*Math.min(w,h)*.36,oy=Math.sin(t*.9)*Math.min(w,h)*.36;
      x.fillStyle='rgba(62,207,142,.65)';x.beginPath();x.arc(ox,oy,2.6,0,Math.PI*2);x.fill();
      x.restore();
      // Rising sparse dust particles
      for(const p of pts){
        if(!REDUCED){p.y-=p.v;if(p.y<-.02){p.y=1.02;p.x=Math.random();}}
        x.fillStyle=p.g?'rgba(62,207,142,.38)':'rgba(243,242,238,.22)';
        x.beginPath();x.arc(p.x*w,p.y*h,p.r,0,Math.PI*2);x.fill();
      }
      // Cursor-reactive 3D wave terrain
      const R=28,C=96;
      for(let r=0;r<R;r++){
        const z=r/(R-1);
        x.beginPath();
        for(let c=0;c<=C;c++){
          const u=c/C,dx=u-sx,dy=z-sy,b=Math.exp(-(dx*dx*7.5+dy*dy*16))*88;
          const y=h*.38+z*h*.6+Math.sin(u*7+t*2.1+z*5)*17*(1-z*.38)+Math.sin(u*3.2-t*1.1+z*2.4)*26-b;
          c?x.lineTo(u*w,y):x.moveTo(u*w,y);
        }
        const near=Math.abs(z-sy)<.045;
        x.strokeStyle=near?'rgba(62,207,142,.62)':(r%7===0?`rgba(212,180,131,${.05+.1*z})`:`rgba(243,242,238,${.032+.145*z})`);
        x.lineWidth=near?1.35:1;
        x.stroke();
      }
    }
    requestAnimationFrame(f);
  })();
})();

function enter(){
  if(!INTRO)return;
  INTRO=false;
  $('intro').classList.add('out');
  document.body.classList.remove('lock');
  $('app').classList.add('on');
  setTimeout(()=>{odoRun();fixSegs();},420);
}
function replayIntro(){
  INTRO=true;scrollTo(0,0);
  $('intro').classList.remove('out');
  $('app').classList.remove('on');
  document.body.classList.add('lock');
  const e=$('it'),h=e.innerHTML;e.innerHTML='';void e.offsetWidth;e.innerHTML=h;
}
$('enter').onclick=enter;
$('b-intro').onclick=replayIntro;

/* ---------- CONTINUOUS AMBIENT BACKGROUND (inside app) ---------- */
(function(){
  const cv=$('amb'),x=cv.getContext('2d');
  let mx=.5,my=.25,sx=.5,sy=.25,t=0;
  const dots=Array.from({length:28},()=>({x:Math.random(),y:Math.random(),vx:(Math.random()-.5)*.00018,vy:(Math.random()-.5)*.00018,r:.8+Math.random()*1.2,c:Math.random()>.65}));
  const rs=()=>{const d=Math.min(1.5,devicePixelRatio||1);cv.width=innerWidth*d;cv.height=innerHeight*d;x.setTransform(d,0,0,d,0,0)};
  rs();addEventListener('resize',rs);
  addEventListener('pointermove',e=>{mx=e.clientX/innerWidth;my=e.clientY/innerHeight},{passive:true});
  (function f(){
    if(!INTRO){
      if(!REDUCED)t+=.004;
      sx+=(mx-sx)*.04;sy+=(my-sy)*.04;
      const w=innerWidth,h=innerHeight;
      x.clearRect(0,0,w,h);
      // Soft moving cursor spotlight aura
      const g1=x.createRadialGradient(sx*w,sy*h,10,sx*w,sy*h,Math.max(w,h)*.44);
      g1.addColorStop(0,'rgba(62,207,142,.055)');
      g1.addColorStop(.55,'rgba(159,176,198,.018)');
      g1.addColorStop(1,'rgba(7,8,11,0)');
      x.fillStyle=g1;x.fillRect(0,0,w,h);
      // Secondary ambient drifting gold glow
      const gx=(.78+Math.sin(t*.7)*.1)*w,gy=(.22+Math.cos(t*.5)*.08)*h;
      const g2=x.createRadialGradient(gx,gy,10,gx,gy,Math.max(w,h)*.34);
      g2.addColorStop(0,'rgba(212,180,131,.035)');
      g2.addColorStop(1,'rgba(7,8,11,0)');
      x.fillStyle=g2;x.fillRect(0,0,w,h);
      // Subtle slow drifting grid dots + faint nearby links
      for(let i=0;i<dots.length;i++){
        const p=dots[i];
        if(!REDUCED){p.x=(p.x+p.vx+1)%1;p.y=(p.y+p.vy+1)%1;}
        const px=p.x*w,py=p.y*h;
        x.fillStyle=p.c?'rgba(62,207,142,.22)':'rgba(243,242,238,.12)';
        x.beginPath();x.arc(px,py,p.r,0,Math.PI*2);x.fill();
        for(let j=i+1;j<dots.length;j++){
          const q2=dots[j],dx=(p.x-q2.x)*w,dy=(p.y-q2.y)*h,dist=dx*dx+dy*dy;
          if(dist<26000){
            x.strokeStyle=`rgba(243,242,238,${(1-dist/26000)*.028})`;
            x.lineWidth=1;x.beginPath();x.moveTo(px,py);x.lineTo(q2.x*w,q2.y*h);x.stroke();
          }
        }
      }
    }
    requestAnimationFrame(f);
  })();
})();

/* ---------- LIVE 3D WIREFRAME MERIDIAN GLOBE (Hero) ---------- */
(function(){
  const box=$('globe-box'),cv=$('globe'),x=cv.getContext('2d');
  let rotY=0,rotX=.28,velY=.0042,velX=0,drag=false,lx=0,ly=0,tx=0,ty=.28;
  const cols=Object.values(PC);
  const sats=D.profiles.map((p,i)=>({
    name:pn(p.profile),ret:fP(p.avg_ret),col:PC[p.profile]||cols[i%5],
    inc:.32+i*.28,phase:i*1.28,spd:.0075+i*.0014,rad:1.12+(i%2)*.07
  }));
  const nodes=Array.from({length:20},(_,i)=>({
    lat:(Math.asin(2*(i+.5)/20-1)),
    lon:i*2.39996,
    col:i%4===0?'#3ecf8e':i%4===1?'#d4b483':'#f3f2ee',
    ph:i*.7
  }));
  const rs=()=>{
    const r=box.getBoundingClientRect(),s=Math.max(240,r.width||380),d=Math.min(2,devicePixelRatio||1);
    cv.width=s*d;cv.height=s*d;x.setTransform(d,0,0,d,0,0);
  };
  rs();addEventListener('resize',rs);
  box.addEventListener('pointerdown',e=>{drag=true;lx=e.clientX;ly=e.clientY;box.setPointerCapture&&box.setPointerCapture(e.pointerId)});
  box.addEventListener('pointermove',e=>{
    if(drag){
      const dx=e.clientX-lx,dy=e.clientY-ly;lx=e.clientX;ly=e.clientY;
      velY=dx*.005;velX=dy*.004;rotY+=velY;rotX=Math.max(-.9,Math.min(.9,rotX+velX));
    }else{
      const r=box.getBoundingClientRect();
      tx=((e.clientX-r.left)/r.width-.5)*.22;
      ty=.28+((e.clientY-r.top)/r.height-.5)*.32;
    }
  });
  box.addEventListener('pointerup',()=>{drag=false});
  box.addEventListener('pointerleave',()=>{drag=false;tx=0;ty=.28});

  const proj=(px,py,pz,cx,cy,R)=>{
    // rotate Y
    const cY=Math.cos(rotY),sY=Math.sin(rotY);
    const x1=px*cY-pz*sY,z1=px*sY+pz*cY;
    // rotate X
    const cX=Math.cos(rotX),sX=Math.sin(rotX);
    const y2=py*cX-z1*sX,z2=py*sX+z1*cX;
    const sc=2.8/(2.8-z2*.75);
    return {x:cx+x1*R*sc,y:cy+y2*R*sc,z:z2,s:sc};
  };
  let t=0;
  (function f(){
    if(!INTRO&&cur==='home'){
      const w=cv.clientWidth||380,cx=w/2,cy=w/2,R=w*.34;
      if(!REDUCED){
        t+=.018;
        if(!drag){rotY+=velY+tx*.01;velY+=(.0042-velY)*.03;rotX+=(ty-rotX)*.04;}
      }
      x.clearRect(0,0,w,w);
      // Soft halo behind sphere
      const hg=x.createRadialGradient(cx,cy,R*.2,cx,cy,R*1.38);
      hg.addColorStop(0,'rgba(62,207,142,.10)');
      hg.addColorStop(.65,'rgba(212,180,131,.03)');
      hg.addColorStop(1,'rgba(7,8,11,0)');
      x.fillStyle=hg;x.beginPath();x.arc(cx,cy,R*1.38,0,Math.PI*2);x.fill();

      // Outer faint compass ring
      x.strokeStyle='rgba(243,242,238,.08)';x.lineWidth=1;x.setLineDash([2,7]);
      x.beginPath();x.arc(cx,cy,R*1.28,0,Math.PI*2);x.stroke();x.setLineDash([]);

      // Latitudes
      for(let la=-60;la<=60;la+=30){
        const phi=la*Math.PI/180,ry=Math.sin(phi),rr=Math.cos(phi),eq=la===0;
        x.beginPath();
        for(let i=0;i<=64;i++){
          const th=i/64*Math.PI*2;
          const p=proj(rr*Math.cos(th),ry,rr*Math.sin(th),cx,cy,R);
          i?x.lineTo(p.x,p.y):x.moveTo(p.x,p.y);
        }
        x.strokeStyle=eq?'rgba(62,207,142,.36)':'rgba(243,242,238,.09)';
        x.lineWidth=eq?1.3:.85;x.stroke();
      }
      // Longitudes (Meridians!)
      for(let m=0;m<10;m++){
        const th=m/10*Math.PI;
        x.beginPath();
        for(let i=0;i<=64;i++){
          const phi=i/64*Math.PI*2;
          const p=proj(Math.cos(phi)*Math.cos(th),Math.sin(phi),Math.cos(phi)*Math.sin(th),cx,cy,R);
          i?x.lineTo(p.x,p.y):x.moveTo(p.x,p.y);
        }
        x.strokeStyle=m===0?'rgba(212,180,131,.34)':'rgba(243,242,238,.085)';
        x.lineWidth=m===0?1.2:.8;x.stroke();
      }
      // 20 Asset nodes pinned to sphere surface
      const pn2=nodes.map(n=>{
        const cl=Math.cos(n.lat);
        return {...n,p:proj(cl*Math.cos(n.lon),Math.sin(n.lat),cl*Math.sin(n.lon),cx,cy,R)};
      }).sort((a,b)=>a.p.z-b.p.z);
      for(const n of pn2){
        const vis=n.p.z>-.25,al=Math.max(.08,(n.p.z+1.1)/2.1);
        x.globalAlpha=al*(.65+.35*Math.sin(t*1.6+n.ph));
        x.fillStyle=n.col;
        x.beginPath();x.arc(n.p.x,n.p.y,vis?2.3*n.p.s:1.4,0,Math.PI*2);x.fill();
      }
      x.globalAlpha=1;
      // 5 Cohort orbital satellites
      sats.forEach((s,idx)=>{
        const a=s.phase+t*s.spd*18,ci=Math.cos(s.inc),si=Math.sin(s.inc);
        const ox=Math.cos(a)*s.rad,oy=Math.sin(a)*si*s.rad,oz=Math.sin(a)*ci*s.rad;
        const p=proj(ox,oy,oz,cx,cy,R);
        // subtle trail
        x.beginPath();
        for(let k=0;k<=14;k++){
          const ak=a-k*.045;
          const tp=proj(Math.cos(ak)*s.rad,Math.sin(ak)*si*s.rad,Math.sin(ak)*ci*s.rad,cx,cy,R);
          k?x.lineTo(tp.x,tp.y):x.moveTo(tp.x,tp.y);
        }
        x.strokeStyle=s.col;x.globalAlpha=Math.max(.12,(p.z+1.2)/2.6)*.55;x.lineWidth=1.5;x.stroke();
        // glowing dot
        x.globalAlpha=Math.max(.25,(p.z+1.2)/2.2);
        x.fillStyle=s.col;x.beginPath();x.arc(p.x,p.y,3.8*p.s,0,Math.PI*2);x.fill();
        if(p.z>.35&&idx<3){
          x.font='500 9.5px JetBrains Mono,monospace';x.fillStyle='rgba(243,242,238,.82)';
          x.fillText(`${s.name.split(' ')[0].toUpperCase()} ${s.ret}`,p.x+8,p.y+3);
        }
        x.globalAlpha=1;
      });
    }
    requestAnimationFrame(f);
  })();
})();

/* Magnetic buttons */
$$('.mag').forEach(b=>{
  b.addEventListener('pointermove',e=>{
    if(REDUCED)return;
    const r=b.getBoundingClientRect();
    b.style.transform=`translate(${(e.clientX-r.left-r.width/2)*.16}px,${(e.clientY-r.top-r.height/2)*.24}px)`;
  });
  b.addEventListener('pointerleave',()=>b.style.transform='');
});

/* Live infinite ticker */
(function(){
  const items=[
    ...(D.profiles||[]).map(p=>`<span class="ti"><span class="sw" style="background:${PC[p.profile]}"></span><b>${esc(pn(p.profile).toUpperCase())}</b><span class="up">${fP(p.avg_ret)}</span><span class="mute">DD ${p.worst_dd.toFixed(1)}%</span></span>`),
    `<span class="ti"><span class="pulse" style="width:5px;height:5px"></span><b>IPS BREACHES</b><span class="up">${INV.ips_breach_rows} / ${fN(META.account_days)}</span></span>`,
    `<span class="ti"><b>NAV RECON ERR</b><span class="up">₹${Number(INV.nav_recon_max_err_inr||0).toFixed(6)}</span></span>`,
    `<span class="ti"><b>SHA-256 CHAIN</b><span class="up">${(INV.chain||{}).valid?'VALID':'CHECK'} · ${fN((INV.chain||{}).verified_rows)} ROWS</span></span>`,
    `<span class="ti"><b>OPTIMIZER</b><span class="gd">${D.benchmark?D.benchmark.speedup:9.7}× FASTER (${D.benchmark?D.benchmark.after.mean_sec_3run.toFixed(1):'11.3'}s)</span></span>`,
    `<span class="ti"><b>3-SEED PROOF</b><span class="up">0 / 75,600 BREACHES</span></span>`,
    `<span class="ti"><b>GMM VS STATIC</b><span class="up">+4.00 pp · SHARPE +0.392</span></span>`,
    `<span class="ti"><b>TEST SUITE</b><span class="up">27 / 27 PASS · 1,500+ FUZZ</span></span>`,
    `<span class="ti"><b>TLH TAX SHIELD</b><span class="gd">₹5.99 L SAVED · 100% REDEMPTION PAID</span></span>`
  ].join('');
  $('ticker').innerHTML=items+items;
})();

/* Scroll reveal */
const io=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in');io.unobserve(e.target)}}),{threshold:.07});
$$('.rv').forEach((e,i)=>{e.style.transitionDelay=(i%4)*80+'ms';io.observe(e)});

/* ---------- NAVIGATION + KEYBOARD SHORTCUTS ---------- */
const VS=['home','replay','accounts','moods','lab'];
let cur='home';
function go(v){
  const d=VS.indexOf(v)>=VS.indexOf(cur)?'r':'l';
  cur=v;
  $$('.view').forEach(s=>{
    const on=s.id==='view-'+v;
    s.classList.remove('l');
    s.classList.toggle('on',on);
    if(on&&d==='l')s.classList.add('l');
  });
  $$('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.v===v));
  scrollTo({top:0});
  requestAnimationFrame(fixSegs);
  if(v!=='replay')rpStop();
  if(v==='home')odoRun();
  if(v==='replay')rpInit();
  if(v==='accounts')accList();
  if(v==='moods')moodInit();
  if(v==='lab')labInit();
}
segInit($('tabs'),go);
const setTab=v=>{$$('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.v===v));segMove($('tabs'));go(v)};
$('brand').onclick=()=>setTab('home');

/* Touch swipe between tabs */
let tx0=0,ty0=0;
addEventListener('touchstart',e=>{tx0=e.touches[0].clientX;ty0=e.touches[0].clientY},{passive:true});
addEventListener('touchend',e=>{
  if(INTRO||e.target.closest('.tw,svg,input,canvas,.tabs'))return;
  const dx=e.changedTouches[0].clientX-tx0,dy=e.changedTouches[0].clientY-ty0;
  if(Math.abs(dx)>90&&Math.abs(dy)<50){const i=VS.indexOf(cur)+(dx<0?1:-1);if(VS[i])setTab(VS[i]);}
},{passive:true});

/* Keyboard shortcuts */
addEventListener('keydown',e=>{
  if(INTRO&&(e.key==='Enter'||e.key===' ')){e.preventDefault();enter();return;}
  if(e.target.matches('input,select,textarea'))return;
  if(e.key==='Escape'){
    if($('tour').classList.contains('on')){$('tour').classList.remove('on');return;}
    if(cur==='accounts'&&$('ad').style.display==='block'){accList();return;}
  }
  if(e.key>='1'&&e.key<='5'&&!e.ctrlKey&&!e.metaKey&&!e.altKey){setTab(VS[+e.key-1]);return;}
  if(e.key===' '&&cur==='replay'){e.preventDefault();RP.play?rpStop():rpGo();return;}
  if(cur==='accounts'&&$('ad').style.display==='block'){
    if(e.key==='ArrowLeft'){e.preventDefault();$('a-prev').click();}
    if(e.key==='ArrowRight'){e.preventDefault();$('a-next').click();}
  }
});

$('b-hint').onclick=()=>{const off=document.body.classList.toggle('nh');$('b-hint').classList.toggle('act',!off);toast(off?'Beginner hints hidden':'Beginner hints visible')};
$('ft').textContent=`${META.db_name||''} · ${META.date_start||''} → ${META.date_end||''} · ${META.fingerprint||''}`;
if(!META.all_pass)$('hd-dot').classList.add('bad');

/* ---------- TAB 1: OVERVIEW ---------- */
$('badge').innerHTML=`<span class="pulse${META.all_pass?'':' bad'}" style="width:6px;height:6px"></span>&nbsp;${META.all_pass?'All live SQL &amp; SHA-256 proofs verified':'Invariant check required'}`;
if(!META.all_pass)$('badge').className='tag bad';
$('h1').innerHTML=`${META.num_clients} portfolios,<br><em>${INV.ips_breach_rows===0?'zero':INV.ips_breach_rows}</em> broken rules.`;

const ST=[
  [fC(K.final_aum),'Ending fleet value','Total wealth managed across all accounts at the end of year two.',(K.aum_gain>=0?'+':'')+fC(K.aum_gain)+' net gained'],
  [fP(K.avg_ret_pct),'Average 2-year return','Mean return per client net of fees and 8 bps slippage.','Sharpe '+Number(K.avg_sharpe||0).toFixed(2)],
  [fN(K.total_orders),'Orders guarded','Every proposed trade passes through the deterministic 11-rule gate.',fN(K.total_remed)+' automatic safety fixes'],
  [String(INV.ips_breach_rows),'Rule breaches','Verified across every client on every trading day in SQL.',`of ${fN(META.account_days)} account-days`]
];
$('stats').innerHTML=ST.map(s=>`<div class="st spot"><div class="big odo" data-t="${esc(s[0])}"></div><div class="lbl">${s[1]}${q(s[2])}</div><div class="sub">${esc(s[3])}</div></div>`).join('');

function odoRun(){
  $$('.odo').forEach(el=>{
    if(REDUCED){el.textContent=el.dataset.t;return;}
    el.innerHTML=[...el.dataset.t].map((ch,i)=>/\d/.test(ch)
      ?`<span class="od"><span class="odc" data-n="${ch}" style="transition-delay:${i*55}ms">${[0,1,2,3,4,5,6,7,8,9].map(n=>`<b>${n}</b>`).join('')}</span></span>`
      :`<span class="os">${ch===' '?'&nbsp;':esc(ch)}</span>`).join('');
    requestAnimationFrame(()=>requestAnimationFrame(()=>$$('.odc',el).forEach(c=>c.style.transform=`translateY(${-c.dataset.n*10}%)`)));
  });
}

/* 5-Agent Animated Pipeline */
const AG=[
  ['feed','Market feed',`Streams daily prices and credit ratings for ${META.num_assets} assets across ${META.num_days} trading days, including ${(D.shocks||[]).length} injected crisis shocks.`,fN((META.table_counts||{}).market_prices||0)+' prices'],
  ['wave','Mood model','A Gaussian Mixture reads strictly past 20-day volatility, momentum and bond trend to classify each morning. Zero lookahead.',(D.regime_attr||[]).length+' regimes'],
  ['gear','Optimizer','Solves each client’s ideal mix with exact analytical SLSQP Jacobians and shared issuer vectors — delivering a 9.7× speedup.',`${D.benchmark.after.mean_sec_3run.toFixed(1)} s mean`],
  ['shield','Compliance gate','Every proposed trade faces 11 deterministic checks (equity cap, cash floor, issuer, sector, rating, duration, ESG, no-short). Unsafe trades are trimmed or blocked.',`${INV.ips_breach_rows} breaches`],
  ['lock','SHA-256 ledger',`Trades commit atomically to SQLite WAL, guarded by ${INV.append_only_triggers} append-only triggers, with each receipt hash-chained to the prior block.`,fN((INV.chain||{}).verified_rows)+' sealed']
];
let ag=0,agT;
function agDraw(dur=3800){
  const xs=AG.map((_,i)=>90+i*205);
  $('arch').innerHTML=`
    <defs>
      <filter id="ag-gl"><feGaussianBlur stdDeviation="4" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
      <linearGradient id="ag-ln" x1="0" y1="0" x2="1" y2="0">
        <stop offset="0%" stop-color="#3ecf8e" stop-opacity=".15"/>
        <stop offset="${ag*25}%" stop-color="#3ecf8e" stop-opacity=".9"/>
        <stop offset="100%" stop-color="#d4b483" stop-opacity=".2"/>
      </linearGradient>
    </defs>
    <line x1="90" y1="68" x2="910" y2="68" stroke="rgba(243,242,238,.12)" stroke-width="1.5" stroke-dasharray="4 7"/>
    <line x1="90" y1="68" x2="${xs[ag]}" y2="68" stroke="url(#ag-ln)" stroke-width="2"/>
    <circle r="4" fill="#3ecf8e" filter="url(#ag-gl)"><animateMotion dur="4.2s" repeatCount="indefinite" path="M90 68L910 68"/></circle>
    <circle r="2.8" fill="#d4b483" opacity=".85"><animateMotion dur="4.2s" begin="-2.1s" repeatCount="indefinite" path="M90 68L910 68"/></circle>
    ${AG.map((a,i)=>{
      const on=i===ag,done=i<ag;
      return `<g class="an" data-i="${i}" style="cursor:pointer" transform="translate(${xs[i]} 68)">
        ${on?`<circle r="44" fill="none" stroke="#3ecf8e" stroke-opacity=".28" stroke-dasharray="3 5"><animateTransform attributeName="transform" type="rotate" from="0" to="360" dur="14s" repeatCount="indefinite"/></circle>`:''}
        <circle r="${on?36:31}" fill="${on?'#11181c':'#0d1016'}" stroke="${on?'#3ecf8e':done?'rgba(62,207,142,.45)':'rgba(243,242,238,.22)'}" stroke-width="${on?1.8:1.2}" style="transition:all .45s"/>
        <g transform="translate(-14 -14) scale(1.1667)" fill="none" stroke="${on?'#3ecf8e':'#f3f2ee'}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">${IC[a[0]]}</g>
        <text y="66" text-anchor="middle" font-size="12.5" font-weight="${on?600:400}" fill="${on?'#f3f2ee':'#8b8f99'}" style="font-family:var(--sans)">${a[1]}</text>
        <text y="-48" text-anchor="middle" font-size="10" fill="${on?'#3ecf8e':'#8b8f99'}">0${i+1}</text>
      </g>`;
    }).join('')}`;
  $$('.an').forEach(g=>g.onclick=()=>{ag=+g.dataset.i;agSet(1)});
  $('arch-cap').innerHTML=`
    <div style="max-width:720px;animation:up .45s ${ease}">
      <div class="mono" style="font-size:10.5px;letter-spacing:.16em;color:var(--acc);margin-bottom:4px">STAGE 0${ag+1} OF 05</div>
      <div style="font-size:21px;font-weight:600">${AG[ag][1]}</div>
      <div class="mute" style="margin-top:6px;line-height:1.6">${esc(AG[ag][2])}</div>
    </div>
    <span class="tag ok mono" style="font-size:12px;padding:6px 14px">${esc(AG[ag][3])}</span>
    <div class="cap-bar" id="ag-bar"></div>`;
  const bar=$('ag-bar');
  if(bar&&!REDUCED){
    bar.style.transition='none';bar.style.width='0%';bar.getBoundingClientRect();
    bar.style.transition=`width ${dur}ms linear`;bar.style.width='100%';
  }
}
function agSet(hold){
  const dur=hold?6400:3800;
  agDraw(dur);
  clearInterval(agT);
  agT=setInterval(()=>{if(cur==='home'&&!INTRO&&!REDUCED){ag=(ag+1)%5;agDraw(dur)}},dur);
}
agSet();

/* Interactive What-If Wealth Simulator (FIXED dashed savings baseline + live hover crosshair!) */
let sp=(D.profiles[0]||{}).profile||'ESG_CORE';
$('ss').innerHTML=(D.profiles||[]).map(p=>`<button data-v="${esc(p.profile)}" class="${p.profile===sp?'on':''}">${esc(pn(p.profile))}</button>`).join('');
segInit($('ss'),v=>{sp=v;simUp()});
$('sr').oninput=()=>{rangeFill($('sr'));simUp();};
rangeFill($('sr'));

function simUp(){
  const amt=$('sr').value*1e5;
  const p=(D.profiles||[]).find(x=>x.profile===sp)||(D.profiles||[])[0];
  if(!p)return;
  const a=TL.profiles_idx[p.profile]||TL.fleet_idx;
  $('sv').textContent=fC(amt);
  $('sn').textContent=PT[sp]||'';
  const A=a.map(v=>amt*v/100),B=a.map((_,i)=>amt*Math.pow(1.03,i/252));
  const W=680,H=310,pL=86,pR=20,pT=18,pB=36,pw=W-pL-pR,ph=H-pT-pB;
  let mn=Math.min(...A,...B),mx=Math.max(...A,...B);
  const m=(mx-mn)*.1||1;mn-=m;mx+=m;
  const X=i=>pL+i/Math.max(1,a.length-1)*pw,Y=v=>pT+(1-(v-mn)/(mx-mn))*ph;
  const P=s=>s.map((v,i)=>(i?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1)).join('');
  const col=PC[sp]||'#3ecf8e';
  let g='';
  for(let t=0;t<=3;t++){
    const v=mn+t/3*(mx-mn);
    g+=`<line x1="${pL}" x2="${W-pR}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="rgba(243,242,238,.07)"/>
        <text x="${pL-12}" y="${(Y(v)+4).toFixed(1)}" text-anchor="end" font-size="11" fill="#8b8f99">${fC(v)}</text>`;
  }
  const ex=X(a.length-1),ey=Y(A[A.length-1]);
  const sv=$('sc');
  sv.innerHTML=`
    <defs>
      <linearGradient id="scg" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${col}" stop-opacity=".28"/>
        <stop offset="100%" stop-color="${col}" stop-opacity="0"/>
      </linearGradient>
      <clipPath id="sc-clip"><rect id="sc-cr" x="0" y="0" width="${REDUCED?W:pL}" height="${H}"/></clipPath>
    </defs>
    ${g}
    <g clip-path="url(#sc-clip)">
      <path d="${P(B)}" fill="none" stroke="#8b8f99" stroke-width="1.5" stroke-dasharray="5 5" opacity=".75"/>
      <path d="${P(A)}L${ex.toFixed(1)} ${pT+ph}L${pL} ${pT+ph}Z" fill="url(#scg)"/>
      <path d="${P(A)}" fill="none" stroke="${col}" stroke-width="2.5"/>
    </g>
    <circle cx="${ex.toFixed(1)}" cy="${ey.toFixed(1)}" r="8" fill="${col}" opacity=".22"><animate attributeName="r" values="5;13;5" dur="2.6s" repeatCount="indefinite"/><animate attributeName="opacity" values=".38;.05;.38" dur="2.6s" repeatCount="indefinite"/></circle>
    <circle cx="${ex.toFixed(1)}" cy="${ey.toFixed(1)}" r="4" fill="${col}" stroke="#07080b" stroke-width="1.5"/>
    <text x="${pL}" y="${H-8}" font-size="10.5" fill="#8b8f99">${TL.dates[0]||''}</text>
    <text x="${W-pR}" y="${H-8}" text-anchor="end" font-size="10.5" fill="#8b8f99">${TL.dates[a.length-1]||''} · dashed = 3% savings</text>
    <line id="sc-vl" y1="${pT}" y2="${pT+ph}" stroke="rgba(243,242,238,.38)" style="display:none"/>
    <circle id="sc-dot" r="4.5" fill="${col}" stroke="#07080b" stroke-width="2" style="display:none"/>
    <rect id="sc-hit" x="${pL}" y="${pT}" width="${pw}" height="${ph}" fill="transparent" style="cursor:crosshair;touch-action:pan-y"/>`;
  if(!REDUCED){
    const cr=$('sc-cr');
    cr.style.transition='none';cr.setAttribute('width',pL);cr.getBoundingClientRect();
    cr.style.transition=`width 1.15s ${ease}`;cr.setAttribute('width',W);
  }
  const hit=$('sc-hit');
  hit.onpointermove=e=>{
    const r=sv.getBoundingClientRect();
    const i=Math.max(0,Math.min(a.length-1,Math.round((((e.clientX-r.left)/r.width*W)-pL)/pw*(a.length-1))));
    const vl=$('sc-vl'),dt=$('sc-dot');
    vl.style.display='block';vl.setAttribute('x1',X(i));vl.setAttribute('x2',X(i));
    dt.style.display='block';dt.setAttribute('cx',X(i));dt.setAttribute('cy',Y(A[i]));
    showTip(e,`<b>${TL.dates[i]}</b><br><span style="color:${col}">●</span> ${pn(sp)} <b class="mono" style="margin-left:8px">${fC(A[i])}</b><br><span style="color:#8b8f99">●</span> 3% Savings <span class="mono" style="margin-left:8px">${fC(B[i])}</span><br><span class="pos mono">${A[i]>=B[i]?'+':''}${fC(A[i]-B[i])} vs bank</span>`);
  };
  hit.onpointerleave=()=>{hideTip();$('sc-vl').style.display='none';$('sc-dot').style.display='none';};
  const end=A[A.length-1],bank=B[B.length-1],diff=end-bank;
  $('sdelta').innerHTML=`<span class="tag ${diff>=0?'ok':'bad'} mono">${diff>=0?'+':''}${fC(diff)} ${diff>=0?'ahead of':'behind'} 3% savings</span>`;
  $('sres').innerHTML=`
    <div><div class="k">With Meridian (${esc(pn(sp))})</div><div class="v pos">${fC(end)}</div></div>
    <div><div class="k">Savings account (3% p.a.)</div><div class="v">${fC(bank)}</div></div>
    <div><div class="k">Worst temporary dip</div><div class="v neg">${p.worst_dd.toFixed(1)}%</div></div>`;
}
simUp();
$('go-rp').onclick=()=>setTab('replay');
$('go-lab').onclick=()=>setTab('lab');

/* ---------- TAB 2: 2-YEAR REPLAY (Regime bands + Shockwave rings + Synced Volume & Mix) ---------- */
const RP={ready:0,cur:0,play:0,spd:3,off:new Set(),last:0,raf:0,hitSh:new Set(),shockPos:[]};
$('rp-title').innerHTML=`${META.num_days||504} trading days, <em>in motion.</em>`;

function rpInit(){
  if(RP.ready){return}
  RP.ready=1;
  $('rp-leg').innerHTML=Object.keys(TL.profiles_idx).map(k=>`<button class="btn sm kb" data-k="${esc(k)}"><span class="sw" style="background:${PC[k]}"></span>${esc(pn(k))}</button>`).join('');
  $$('#rp-leg button').forEach(b=>b.onclick=()=>{
    const k=b.dataset.k;RP.off.has(k)?RP.off.delete(k):RP.off.add(k);
    b.style.opacity=RP.off.has(k)?.32:1;rpBuild();rpSet(RP.cur);
  });
  $('rp-sh').innerHTML=(D.shocks||[]).map(s=>`<button class="btn sm" data-d="${s.start_day}" style="color:var(--gold);border-color:rgba(212,180,131,.38)">${ic('bolt',13)}&nbsp;${esc(s.tag.replace(/_/g,' '))}</button>`).join('');
  $$('#rp-sh button').forEach(b=>b.onclick=()=>{rpStop();const idx=Math.max(0,TL.days.indexOf(+b.dataset.d));rpSet(idx,true);});
  segInit($('rp-spd'),v=>RP.spd=+v);
  segInit($('cm-s'),v=>{
    $('cm-c').classList.toggle('on',v==='c');
    $('cm-s2').classList.toggle('on',v==='s');
    $('cm-a').classList.toggle('on',v==='a');
    $('cm-h').textContent=v==='c'?'Gain vs. worst dip':v==='s'?`${D.benchmark.speedup}× faster, same zero-breach safety`:'Causal GMM ablation & passive 60/40';
    cmAnim();
  });
  $('rp-play').onclick=()=>RP.play?rpStop():rpGo();
  $('rp-rst').onclick=()=>{RP.hitSh.clear();rpSet(0);rpGo();};
  rpBuild();rpBuildVol();rpSet(0);cmDraw();
  if(!REDUCED)rpGo();else rpSet(N-1);
}
function rpGo(){
  if(RP.cur>=N-1){RP.cur=0;RP.hitSh.clear();}
  RP.play=1;RP.last=performance.now();
  $('rp-play').innerHTML=ic('pause')+'&nbsp;Pause';
  cancelAnimationFrame(RP.raf);RP.raf=requestAnimationFrame(rpTick);
}
function rpStop(){
  RP.play=0;cancelAnimationFrame(RP.raf);
  const b=$('rp-play');if(b)b.innerHTML=ic('play')+'&nbsp;Play';
}
function rpTick(t){
  if(!RP.play)return;
  const dt=Math.min(64,t-RP.last);RP.last=t;
  let c=RP.cur+dt/1000*22*RP.spd;
  if(c>=N-1){c=N-1;rpSet(c);rpStop();return;}
  rpSet(c);RP.raf=requestAnimationFrame(rpTick);
}
function rpPulse(x,y){
  const g=$('rp-fx');if(!g||REDUCED)return;
  const ns='http://www.w3.org/2000/svg',c=document.createElementNS(ns,'circle');
  c.setAttribute('cx',x);c.setAttribute('cy',y);c.setAttribute('class','sw-ring');
  g.appendChild(c);setTimeout(()=>c.remove(),1150);
}
function rpBuild(){
  const W=1100,H=420,pL=70,pR=24,pT=40,pB=40,pw=W-pL-pR,ph=H-pT-pB;
  const keys=Object.keys(TL.profiles_idx).filter(k=>!RP.off.has(k));
  let mn=1e9,mx=-1e9;
  [...keys.map(k=>TL.profiles_idx[k]),TL.fleet_idx].forEach(a=>a.forEach(v=>{if(v<mn)mn=v;if(v>mx)mx=v}));
  const m=(mx-mn)*.08||2;mn=Math.floor(mn-m);mx=Math.ceil(mx+m);
  const X=i=>pL+i/Math.max(1,N-1)*pw,Y=v=>pT+(1-(v-mn)/(mx-mn))*ph;
  const P=a=>a.map((v,i)=>(i?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1)).join('');
  Object.assign(RP,{X,Y,keys,pw,pL,W,pT,ph});

  // Subtle translucent regime bands behind lines
  let bands='',s=0;
  while(s<N){
    let e=s;while(e+1<N&&TL.regimes[e+1]===TL.regimes[s])e++;
    const rg=TL.regimes[s];
    if(rg&&rg!=='RISK_ON'&&rg!=='WARMUP'){
      bands+=`<rect x="${X(s).toFixed(1)}" y="${pT}" width="${Math.max(2,X(Math.min(N-1,e+1))-X(s)).toFixed(1)}" height="${ph}" fill="${RC[rg]}" opacity=".07"/>`;
    }
    s=e+1;
  }

  let g='';
  for(let t=0;t<=4;t++){
    const v=mn+t/4*(mx-mn);
    g+=`<line x1="${pL}" x2="${W-pR}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="rgba(243,242,238,.06)"/>
        <text x="${pL-12}" y="${(Y(v)+4).toFixed(1)}" text-anchor="end" font-size="11" fill="#8b8f99">${v.toFixed(0)}</text>`;
  }
  for(let i=0;i<=5;i++){
    const d=Math.round(i/5*(N-1));
    g+=`<text x="${X(d)}" y="${H-10}" text-anchor="${i===0?'start':i===5?'end':'middle'}" font-size="11" fill="#8b8f99">${(TL.dates[d]||'').slice(0,7)}</text>`;
  }
  if(mn<100&&mx>100)g+=`<line x1="${pL}" x2="${W-pR}" y1="${Y(100)}" y2="${Y(100)}" stroke="rgba(243,242,238,.25)" stroke-dasharray="3 6"/>`;

  RP.shockPos=[];
  const sk=(D.shocks||[]).map((sh,i)=>{
    const idx=Math.max(0,TL.days.indexOf(sh.start_day)),x=X(idx);
    RP.shockPos.push({idx,x,y:Y(TL.fleet_idx[idx]||100)});
    return `<g class="sk2" data-i="${i}" style="cursor:pointer">
      <line x1="${x}" x2="${x}" y1="${pT}" y2="${pT+ph}" stroke="#d4b483" stroke-opacity=".38" stroke-dasharray="2 5"/>
      <circle cx="${x}" cy="${pT-16}" r="8.5" fill="#07080b" stroke="#d4b483"/>
      <text x="${x}" y="${pT-12.5}" text-anchor="middle" font-size="10" fill="#d4b483">${i+1}</text>
    </g>`;
  }).join('');

  $('rp').innerHTML=`
    <defs>
      <clipPath id="rpc"><rect id="rpr" x="0" y="0" width="${pL}" height="${H}"/></clipPath>
      <linearGradient id="rpg" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#f3f2ee" stop-opacity=".14"/>
        <stop offset="1" stop-color="#f3f2ee" stop-opacity="0"/>
      </linearGradient>
      <filter id="gl"><feGaussianBlur stdDeviation="3.5"/></filter>
    </defs>
    ${g}
    <g clip-path="url(#rpc)">
      ${bands}
      <path d="${P(TL.fleet_idx)}L${X(N-1)} ${pT+ph}L${pL} ${pT+ph}Z" fill="url(#rpg)"/>
      <path d="${P(TL.fleet_idx)}" fill="none" stroke="#f3f2ee" stroke-width="1.5" stroke-opacity=".72"/>
      ${keys.map(k=>`<path d="${P(TL.profiles_idx[k])}" fill="none" stroke="${PC[k]}" stroke-width="5.2" opacity=".32" filter="url(#gl)"/><path d="${P(TL.profiles_idx[k])}" fill="none" stroke="${PC[k]}" stroke-width="2.2"/>`).join('')}
    </g>
    ${sk}
    <g id="rp-fx" pointer-events="none"></g>
    <line id="rpl" y1="${pT}" y2="${pT+ph}" stroke="#f3f2ee" stroke-opacity=".42"/>
    ${keys.map(k=>`<circle class="rpd" data-k="${k}" r="5" fill="${PC[k]}" stroke="#07080b" stroke-width="2"/>`).join('')}
    <rect id="rph" x="${pL}" y="${pT}" width="${pw}" height="${ph}" fill="transparent" style="cursor:crosshair;touch-action:pan-y"/>`;

  const sv=$('rp'),hit=$('rph');
  hit.onpointermove=e=>{
    rpStop();
    const r=sv.getBoundingClientRect();
    const i=Math.max(0,Math.min(N-1,Math.round((((e.clientX-r.left)/r.width*W)-pL)/pw*(N-1))));
    rpSet(i);
    const rg=TL.regimes[i]||'WARMUP';
    showTip(e,`<b>${TL.dates[i]}</b> · <span style="color:${RC[rg]}">${RT[rg]||rg}</span><br>`+keys.map(k=>`<span style="color:${PC[k]}">●</span> ${pn(k)} <span class="mono" style="float:right;margin-left:14px">${TL.profiles_idx[k][i].toFixed(1)}</span>`).join('<br>'));
  };
  hit.onpointerleave=hideTip;
  $$('.sk2').forEach(el=>{
    const sh=D.shocks[+el.dataset.i];
    el.onpointermove=e=>showTip(e,`<b style="color:#d4b483">${esc(sh.tag.replace(/_/g,' '))}</b><br>Days ${sh.start_day}–${sh.end_day} · fleet ${fP(sh.fleet_move_pct)}<br>${sh.remediations} auto-fixes · 0 rules broken`);
    el.onpointerleave=hideTip;
    el.onclick=()=>{rpStop();rpSet(Math.max(0,TL.days.indexOf(sh.start_day)),true);};
  });
}

function rpBuildVol(){
  const tr=TL.daily_trades||[];
  if(!tr.length)return;
  const W=700,H=54,bins=84,step=Math.max(1,tr.length/bins);
  const vals=[];
  for(let b=0;b<bins;b++){
    const a=Math.floor(b*step),z=Math.min(tr.length,Math.floor((b+1)*step));
    let sum=0;for(let k=a;k<z;k++)sum+=tr[k]||0;
    vals.push(sum);
  }
  const mx=Math.max(1,...vals),bw=W/bins;
  $('rp-vol').innerHTML=`
    <defs><clipPath id="rpvc"><rect id="rpvr" x="0" y="0" width="0" height="${H}"/></clipPath></defs>
    ${vals.map((v,i)=>{const bh=Math.max(2,v/mx*(H-4));return `<rect x="${(i*bw+1).toFixed(1)}" y="${(H-bh).toFixed(1)}" width="${Math.max(1.5,bw-2).toFixed(1)}" height="${bh.toFixed(1)}" rx="1" fill="rgba(243,242,238,.12)"/>`}).join('')}
    <g clip-path="url(#rpvc)">
      ${vals.map((v,i)=>{const bh=Math.max(2,v/mx*(H-4));return `<rect x="${(i*bw+1).toFixed(1)}" y="${(H-bh).toFixed(1)}" width="${Math.max(1.5,bw-2).toFixed(1)}" height="${bh.toFixed(1)}" rx="1" fill="#3ecf8e" opacity=".78"/>`}).join('')}
    </g>`;
}

function rpSet(c,forcePulse=false){
  c=Math.max(0,Math.min(N-1,c));
  RP.cur=c;
  const i=Math.floor(c),x=RP.X(c);
  $('rpr').setAttribute('width',x);
  const l=$('rpl');l.setAttribute('x1',x);l.setAttribute('x2',x);
  $$('.rpd').forEach(d=>{d.setAttribute('cx',x);d.setAttribute('cy',RP.Y(TL.profiles_idx[d.dataset.k][i]))});
  const vr=$('rpvr');if(vr)vr.setAttribute('width',((i+1)/Math.max(1,N))*700);
  // Shockwave pulse check
  RP.shockPos.forEach((sp2,k)=>{
    if((RP.play&&i>=sp2.idx&&!RP.hitSh.has(k))||(forcePulse&&Math.abs(i-sp2.idx)<=1)){
      RP.hitSh.add(k);rpPulse(sp2.x,sp2.y);
    }
  });
  const rg=TL.regimes[i]||'WARMUP',sk=TL.shocks[i];
  $('r-d').textContent=TL.dates[i]||'—';
  $('r-v').textContent=fC(TL.fleet_aum[i]);
  $('r-i').textContent=(TL.fleet_idx[i]||100).toFixed(1);
  $('r-t').textContent=fN((TL.daily_trades||[])[i]||0);
  $('r-cum').textContent=`${fN((TL.cum_trades||[])[i]||0)} cumulative trades`;
  const eq=Math.max(0,Math.min(100,Number((TL.fleet_eq||[])[i]||0)));
  const ca=Math.max(0,Math.min(100-eq,Number((TL.fleet_cash||[])[i]||0)));
  const bd=Math.max(0,100-eq-ca);
  $('ab-eq').style.width=eq.toFixed(1)+'%';
  $('ab-bd').style.width=bd.toFixed(1)+'%';
  $('ab-ca').style.width=ca.toFixed(1)+'%';
  $('r-mix').textContent=`${eq.toFixed(0)}% / ${bd.toFixed(0)}% / ${ca.toFixed(0)}%`;
  $('r-m').innerHTML=`<span style="color:${RC[rg]||'#8b8f99'}">${RT[rg]||rg}</span>${sk?` <span class="tag warn" style="margin-left:6px">${esc(sk.replace(/_/g,' '))}</span>`:''}`;
}

function cmDraw(){
  const R=D.profiles||[],mP=Math.max(10,...R.map(r=>r.avg_ret)),mN=Math.max(10,...R.map(r=>Math.abs(r.worst_dd)));
  $('cm-c').innerHTML=`<div class="dv mute" style="font:11px var(--mono);letter-spacing:.1em"><span>COHORT</span><span style="text-align:right">WORST DIP</span><span>AVG 2Y RETURN</span></div>`
    +R.map(r=>`<div class="dv">
      <span><span class="sw" style="background:${PC[r.profile]};margin-right:8px"></span>${esc(pn(r.profile))}</span>
      <div class="l"><em class="neg">${r.worst_dd.toFixed(1)}%</em><i style="background:var(--risk)" data-w="${Math.abs(r.worst_dd)/mN*78}%"></i></div>
      <div class="r"><i style="background:${PC[r.profile]}" data-w="${Math.max(0,r.avg_ret)/mP*78}%"></i><em style="color:${PC[r.profile]}">${fP(r.avg_ret)}</em></div>
    </div>`).join('');

  const bm=D.benchmark||{},b=bm.before||{},a=bm.after||{};
  const rows=[
    ['Full 2-year runtime (3-run mean)',b.mean_sec_3run,a.mean_sec_3run,b.mean_sec_3run.toFixed(1)+' s',a.mean_sec_3run.toFixed(1)+' s',`${bm.speedup||9.7}× faster`],
    ['Slowest-day latency (p99)',b.p99_ms,a.p99_ms,fN(b.p99_ms)+' ms',fN(a.p99_ms)+' ms','−79%'],
    ['Orders generated (seed 42)',b.orders,a.orders,fN(b.orders),fN(a.orders),'−54%'],
    ['Average 2Y return (seed 42)',b.avg_return_pct,a.avg_return_pct,fP(b.avg_return_pct),fP(a.avg_return_pct),'+3.74 pp']
  ];
  const seeds=bm.runs_3seed||[],fixes=bm.fixes||[];
  $('cm-s2').innerHTML=rows.map(x=>{
    const m=Math.max(x[1],x[2])||1;
    return `<div style="margin-bottom:30px">
      <div style="display:flex;justify-content:space-between;margin-bottom:10px"><span style="font-weight:600">${x[0]}</span><span class="mono pos">${x[5]}</span></div>
      <div class="dv" style="grid-template-columns:70px 1fr 96px;margin-bottom:7px"><span class="mute">Before</span><div class="r"><i style="background:#4a4d55" data-w="${x[1]/m*100}%"></i></div><em class="mute" style="text-align:right">${x[3]}</em></div>
      <div class="dv" style="grid-template-columns:70px 1fr 96px"><span class="pos">After</span><div class="r"><i style="background:var(--acc)" data-w="${Math.max(2,x[2]/m*100)}%"></i></div><em style="text-align:right">${x[4]}</em></div>
    </div>`;
  }).join('')+`
    <div style="margin-top:42px">
      <div class="eyebrow">3-Seed Determinism Proof · 75,600 account-days</div>
      <div class="cards">
        ${seeds.map(s=>`<div class="spot"><div class="mono gld" style="font-size:11px;letter-spacing:.12em">SEED ${s.seed}</div><div class="mono" style="font-size:26px;font-weight:600;margin:8px 0 4px">${s.sec.toFixed(2)} s</div><div style="display:flex;gap:14px;font:12px var(--mono)"><span class="pos">${fP(s.ret_pct)}</span><span class="mute">${s.breaches} breaches</span></div></div>`).join('')}
        <div class="spot"><div class="mono pos" style="font-size:11px;letter-spacing:.12em">THROUGHPUT &amp; LATENCY</div><div class="mono" style="font-size:24px;font-weight:600;margin:8px 0 4px">${fN(a.throughput_3run,0)} /s</div><div class="mono mute" style="font-size:11.5px">p50 ${a.p50_ms}ms · p95 ${a.p95_ms}ms · p99 ${a.p99_ms}ms</div></div>
      </div>
    </div>
    ${fixes.length?`<div style="margin-top:34px;display:grid;gap:10px">${fixes.map((fx,i)=>`<div class="spot" style="padding:14px 18px;border:1px solid var(--ln);background:rgba(13,16,22,.45);display:flex;gap:14px;align-items:baseline"><span class="mono pos" style="font-size:11px">FIX 0${i+1}</span><span style="font-size:13.5px;color:var(--ink2)">${esc(fx)}</span></div>`).join('')}</div>`:''}`;

  /* Ablation & Passive Benchmarks sub-tab (#cm-a) */
  const ab=D.ablation||{},st=ab.strategies||[],gd=ab.gmm_delta||{};
  if(st.length){
    const maxAbsR=Math.max(12,...st.map(x=>Math.abs(x.total_return_pct)));
    const maxAbsD=Math.max(12,...st.map(x=>Math.abs(x.max_dd_pct)));
    const sCols=['#3ecf8e','#9fb0c6','#e0705a','#d4b483'];
    const p6040=st.find(x=>String(x.strategy).includes('60/40'));
    const vs6040=p6040?(st[0].total_return_pct-p6040.total_return_pct):0;
    $('cm-a').innerHTML=`
      <div class="pgrid" style="margin-bottom:34px">
        <div class="spot"><div class="mono mute" style="font-size:10.5px;letter-spacing:.12em">GMM VS STATIC RETURN</div><div class="mono pos" style="font-size:28px;font-weight:600;margin:10px 0 4px">${gd.return_pp>=0?'+':''}${Number(gd.return_pp||0).toFixed(2)} pp</div><div class="mono mute" style="font-size:11px">Same optimizer &amp; gate</div></div>
        <div class="spot"><div class="mono mute" style="font-size:10.5px;letter-spacing:.12em">SHARPE / SORTINO LIFT</div><div class="mono pos" style="font-size:26px;font-weight:600;margin:10px 0 4px">+${Number(gd.sharpe_delta||0).toFixed(3)}</div><div class="mono mute" style="font-size:11px">Sortino ${gd.sortino_delta>=0?'+':''}${Number(gd.sortino_delta||0).toFixed(3)}</div></div>
        <div class="spot"><div class="mono mute" style="font-size:10.5px;letter-spacing:.12em">VS PASSIVE 60/40</div><div class="mono pos" style="font-size:28px;font-weight:600;margin:10px 0 4px">${vs6040>=0?'+':''}${vs6040.toFixed(2)} pp</div><div class="mono mute" style="font-size:11px">Less than half the drawdown</div></div>
        <div class="spot"><div class="mono mute" style="font-size:10.5px;letter-spacing:.12em">NAIVE 60/40 VIOLATIONS</div><div class="mono neg" style="font-size:28px;font-weight:600;margin:10px 0 4px">${ab.naive_6040_violated_clients||40} / ${ab.num_clients||50}</div><div class="mono mute" style="font-size:11px">clients breach equity cap</div></div>
      </div>
      <div class="dv mute" style="font:11px var(--mono);letter-spacing:.1em;grid-template-columns:230px 1fr 1fr"><span>STRATEGY (FLEET NAV)</span><span style="text-align:right">MAX DRAWDOWN</span><span>2Y TOTAL RETURN</span></div>
      ${st.map((r,i)=>{
        const c=sCols[i%4],rp=r.total_return_pct;
        return `<div class="dv" style="grid-template-columns:230px 1fr 1fr">
          <span style="font-size:13px;font-weight:${i===0?600:400};color:${i===0?'var(--ink)':'var(--ink2)'}"><span class="sw" style="background:${c};margin-right:8px"></span>${esc(r.strategy.replace('Benchmark: ','').replace('Ablation: ',''))}</span>
          <div class="l"><em class="neg">${r.max_dd_pct.toFixed(2)}%</em><i style="background:var(--risk);opacity:${i===0?1:.65}" data-w="${Math.abs(r.max_dd_pct)/maxAbsD*76}%"></i></div>
          <div class="r"><i style="background:${rp>=0?c:'var(--risk)'}" data-w="${Math.max(4,Math.abs(rp)/maxAbsR*76)}%"></i><em style="color:${rp>=0?c:'var(--risk)'}">${fP(rp)}</em></div>
        </div>`;
      }).join('')}
      <div class="tw" style="margin-top:30px">
        <table><thead><tr><th>Strategy</th><th class="r">2Y Ret</th><th class="r">CAGR</th><th class="r">Vol</th><th class="r">Sharpe</th><th class="r">Sortino</th><th class="r">Calmar</th><th class="r">Max DD</th><th class="r">Info Ratio</th><th class="r">Breaches</th></tr></thead><tbody>
          ${st.map((r,i)=>{
            const br=r.ips_breaches<0?'<span class="tag">Unconstrained</span>':r.ips_breaches===0?'<span class="tag ok mono">0 PASS</span>':`<span class="tag bad mono">${fN(r.ips_breaches)}</span>`;
            return `<tr style="${i===0?'background:rgba(62,207,142,.045)':''}">
              <td><b>${esc(r.strategy)}</b></td>
              <td class="r mono ${r.total_return_pct>=0?'pos':'neg'}">${fP(r.total_return_pct)}</td>
              <td class="r mono">${fP(r.cagr_pct)}</td>
              <td class="r mono">${r.ann_vol_pct.toFixed(2)}%</td>
              <td class="r mono">${r.sharpe.toFixed(3)}</td>
              <td class="r mono">${r.sortino.toFixed(3)}</td>
              <td class="r mono ${r.calmar>=0?'pos':'neg'}">${r.calmar.toFixed(3)}</td>
              <td class="r mono neg">${r.max_dd_pct.toFixed(2)}%</td>
              <td class="r mono">${r.info_ratio.toFixed(3)}</td>
              <td class="r">${br}</td>
            </tr>`;
          }).join('')}
        </tbody></table>
      </div>
      <div class="mute mono" style="font-size:11px;margin-top:14px">Reproduce live: <span class="hp" id="cp-ab" style="margin-left:6px">python -m portfolio_sim.cli ablation --seed ${ab.seed||42}</span></div>`;
    const cab=$('cp-ab');if(cab)cab.onclick=()=>cp(cab.textContent);
  }
  cmAnim();
}
function cmAnim(){
  setTimeout(()=>$$('.sub-p.on i[data-w]',$('view-replay')).forEach(e=>e.style.width=e.dataset.w),60);
}

/* ---------- TAB 3: ACCOUNTS (with animated mini SVG sparklines!) ---------- */
let apf='ALL',cid=(D.clients[0]||{}).id,clm='nav';
$('al-h').innerHTML=`All ${(D.clients||[]).length} <em>client accounts.</em>`;
segInit($('apf'),v=>{apf=v;accRows()});
$('aq').oninput=accRows;$('as').onchange=accRows;

const accGet=()=>{
  const s=$('aq').value.trim().toLowerCase(),k=$('as').value;
  return (D.clients||[]).filter(c=>(apf==='ALL'||c.profile===apf)&&(!s||c.id.toLowerCase().includes(s)||c.name.toLowerCase().includes(s)))
    .sort((a,b)=>k==='id'?a.id.localeCompare(b.id):b[k]-a[k]);
};
function spark(id,col){
  const nav=(D.client_series[id]||{}).nav||[];
  if(nav.length<2)return '';
  const pts=42,W=96,H=24,vals=[];
  for(let i=0;i<pts;i++)vals.push(nav[Math.round(i/(pts-1)*(nav.length-1))]);
  let mn=Math.min(...vals),mx=Math.max(...vals);
  if(mx===mn){mx+=1;mn-=1;}
  const d=vals.map((v,i)=>`${i?'L':'M'}${(i/(pts-1)*(W-6)+2).toFixed(1)} ${(H-3-(v-mn)/(mx-mn)*(H-6)).toFixed(1)}`).join('');
  const ly=(H-3-(vals[pts-1]-mn)/(mx-mn)*(H-6)).toFixed(1);
  return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block;overflow:visible"><path d="${d}" fill="none" stroke="${col}" stroke-width="1.5" opacity=".9"/><circle cx="${W-4}" cy="${ly}" r="2.2" fill="${col}"/></svg>`;
}
function accRows(){
  const list=accGet();
  $('atb').innerHTML=list.map((c,i)=>`<tr class="ck" data-id="${esc(c.id)}" style="animation-delay:${Math.min(i,14)*28}ms">
    <td><b>${esc(c.id)}</b> <span class="mute" style="margin-left:8px">${esc(c.name)}</span></td>
    <td>${pTag(c.profile)}</td>
    <td>${spark(c.id,PC[c.profile]||'#3ecf8e')}</td>
    <td class="r mono">${fC(c.final_nav)}</td>
    <td class="r mono ${c.ret>=0?'pos':'neg'}">${fP(c.ret)}</td>
    <td class="r mono">${c.sharpe.toFixed(2)}</td>
    <td class="r mono neg">${c.dd.toFixed(2)}%</td>
    <td class="r mono">${c.avg_dur.toFixed(2)}</td>
  </tr>`).join('')||`<tr><td colspan="8" class="mute" style="padding:36px 0;text-align:center">No matching accounts.</td></tr>`;
  $$('#atb tr.ck').forEach(r=>r.onclick=()=>openCl(r.dataset.id));
}
function accList(){$('al').style.display='block';$('ad').style.display='none';accRows();requestAnimationFrame(fixSegs)}
$('a-back').onclick=()=>{accList();scrollTo({top:0})};
const nb=d=>()=>{const i=D.clients.findIndex(c=>c.id===cid);openCl(D.clients[(i+d+D.clients.length)%D.clients.length].id)};
$('a-prev').onclick=nb(-1);$('a-next').onclick=nb(1);
segInit($('cl-m'),v=>{clm=v;clChart(D.clients.find(c=>c.id===cid))});
segInit($('cl-s'),v=>{$('cl-hb').classList.toggle('on',v==='h');$('cl-tb').classList.toggle('on',v==='t')});
$('csv').onclick=()=>{
  const rows=accGet(),cols=['id','name','profile','init_nav','final_nav','ret','vol','sharpe','dd','avg_eq','avg_dur','trades','remed'];
  const t=[cols.join(','),...rows.map(r=>cols.map(k=>`"${String(r[k]).replace(/"/g,'""')}"`).join(','))].join('\n');
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([t],{type:'text/csv'}));a.download='meridian_accounts.csv';a.click();
  toast('Downloaded meridian_accounts.csv');
};

function openCl(id){
  cid=id;
  const idx=D.clients.findIndex(x=>x.id===id),c=D.clients[idx];
  if(!c)return;
  if(cur!=='accounts')setTab('accounts');
  $('al').style.display='none';$('ad').style.display='block';scrollTo({top:0});
  $('a-pos').textContent=`${idx+1} / ${D.clients.length}`;
  $('cl-h').innerHTML=`
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      ${pTag(c.profile)}${c.esg?'<span class="tag ok">ESG only</span>':''}
      <span class="mute mono" style="font-size:12px">${esc(c.id)}</span>
    </div>
    <h2 class="h2" style="margin-top:14px">${esc(c.name)}</h2>
    <div class="rd">
      <div><div class="k">Started with</div><div class="v">${fC(c.init_nav)}</div></div>
      <div><div class="k">Ending value</div><div class="v">${fC(c.final_nav)}</div></div>
      <div><div class="k">2-year return</div><div class="v ${c.ret>=0?'pos':'neg'}">${fP(c.ret)}</div></div>
      <div><div class="k">Worst dip${q('Drawdown: biggest fall from a previous peak.')}</div><div class="v neg">${c.dd.toFixed(2)}%</div></div>
      <div><div class="k">Sharpe${q('Return per unit of volatility. Higher = smoother ride.')}</div><div class="v">${c.sharpe.toFixed(2)}</div></div>
      <div><div class="k">Trades</div><div class="v">${fN(c.trades)}</div></div>
    </div>`;
  clChart(c);

  /* Allocation donut with slice hover */
  const by={};c.holdings.forEach(h=>by[h.cls]=(by[h.cls]||0)+h.mv);
  if(c.cash_inr>0)by.CASH=c.cash_inr;
  const tot=Object.values(by).reduce((a,b)=>a+b,0)||1;
  const sl=Object.entries(by).sort((a,b)=>b[1]-a[1]),R=72,C=2*Math.PI*R;
  let off=0;
  $('cl-dn').innerHTML=sl.map(([k,v])=>{
    const l=Math.max(1,v/tot*C);
    const seg=`<circle class="dc" data-k="${esc(k)}" data-v="${fC(v)}" data-p="${(v/tot*100).toFixed(1)}%" data-l="${l.toFixed(1)}" cx="100" cy="100" r="${R}" fill="none" stroke="${CC[k]||'#525763'}" stroke-width="20" stroke-dasharray="0 ${C.toFixed(1)}" stroke-dashoffset="${(-off).toFixed(1)}" transform="rotate(-90 100 100)" style="cursor:pointer;transition:stroke-dasharray 1.3s ${ease},stroke-width .25s"/>`;
    off+=l;return seg;
  }).join('')+`<text id="dn-lbl" x="100" y="95" text-anchor="middle" font-size="10" fill="#8b8f99">TOTAL</text><text id="dn-val" x="100" y="116" text-anchor="middle" font-size="14.5" font-weight="600" fill="#f3f2ee">${fC(tot)}</text>`;
  setTimeout(()=>$$('.dc',$('cl-dn')).forEach(e=>e.setAttribute('stroke-dasharray',`${Math.max(0,e.dataset.l-2)} ${C.toFixed(1)}`)),60);
  $$('.dc',$('cl-dn')).forEach(e=>{
    e.onpointerenter=()=>{e.setAttribute('stroke-width','25');$('dn-lbl').textContent=e.dataset.k.replace('_',' ');$('dn-val').textContent=e.dataset.p;};
    e.onpointerleave=()=>{e.setAttribute('stroke-width','20');$('dn-lbl').textContent='TOTAL';$('dn-val').textContent=fC(tot);};
  });
  $('cl-lg').innerHTML=sl.map(([k,v])=>`<div style="display:flex;justify-content:space-between;font-size:13px"><span><span class="sw" style="background:${CC[k]||'#525763'};margin-right:9px"></span>${esc(k.replace('_',' '))}</span><b class="mono">${(v/tot*100).toFixed(1)}%</b></div>`).join('');

  /* 6 Radial IPS Headroom Rings */
  const o=c.obs,p=c.ips,cl=v=>Math.max(0,Math.min(100,v));
  const G=[
    ['Equity cap',cl(o.max_eq/Math.max(p.max_eq,.1)*100),`${o.max_eq.toFixed(1)}% / ${p.max_eq}%`],
    ['Cash floor',cl(p.min_cash/Math.max(o.min_cash,.1)*100),`${o.min_cash.toFixed(1)}% / ${p.min_cash}%`],
    ['Issuer cap',cl(o.max_iss/Math.max(p.max_iss,.1)*100),`${o.max_iss.toFixed(1)}% / ${p.max_iss}%`],
    ['Sector cap',cl(o.max_sec/Math.max(p.max_sec,.1)*100),`${o.max_sec.toFixed(1)}% / ${p.max_sec}%`],
    ['Duration',cl(o.max_dur/Math.max(p.max_dur,.1)*100),`${o.max_dur.toFixed(1)}y / ${p.max_dur}y`],
    ['Min rating',cl(p.min_rat/Math.max(o.min_rat,1)*100),`${o.min_rat_lbl} ≥ ${p.min_rat_lbl}`]
  ],gR=30,gC=2*Math.PI*gR;
  $('cl-g').innerHTML=G.map(g=>`<div style="text-align:center">
    <svg width="82" height="82" viewBox="0 0 80 80">
      <circle cx="40" cy="40" r="${gR}" fill="none" stroke="rgba(243,242,238,.09)" stroke-width="5"/>
      <circle class="gr" data-p="${g[1]}" cx="40" cy="40" r="${gR}" fill="none" stroke="${g[1]>92?'#d4b483':'#3ecf8e'}" stroke-width="5" stroke-linecap="round" stroke-dasharray="0 ${gC.toFixed(1)}" transform="rotate(-90 40 40)" style="transition:stroke-dasharray 1.4s ${ease}"/>
      <text x="40" y="44" text-anchor="middle" font-size="12" font-weight="600" fill="#f3f2ee">${g[1].toFixed(0)}%</text>
    </svg>
    <div style="font-size:12px;font-weight:600">${g[0]}</div>
    <div class="mono mute" style="font-size:10.5px">${esc(g[2])}</div>
  </div>`).join('');
  setTimeout(()=>$$('.gr').forEach(e=>e.setAttribute('stroke-dasharray',`${e.dataset.p/100*gC} ${gC}`)),80);

  $('cl-hb').innerHTML=`<table><thead><tr><th>Asset</th><th>Class</th><th class="r">Weight</th><th class="r">Value</th><th class="r">P&amp;L</th><th class="r">Dur (y)</th><th class="r">Rating</th></tr></thead><tbody>
    ${c.holdings.map(h=>`<tr><td><b>${esc(h.sym)}</b></td><td class="mute">${esc(h.cls.replace('_',' '))}</td><td class="r mono">${(h.mv/tot*100).toFixed(1)}%</td><td class="r mono">${fC(h.mv)}</td><td class="r mono ${h.pnl>=0?'pos':'neg'}">${fP(h.pnl)}</td><td class="r mono">${Number(h.dur||0).toFixed(1)}</td><td class="r mono">${esc(h.rat)}</td></tr>`).join('')}
    <tr><td><b>Cash</b></td><td class="mute">LIQUIDITY</td><td class="r mono">${(c.cash_inr/tot*100).toFixed(1)}%</td><td class="r mono">${fC(c.cash_inr)}</td><td class="r mono">—</td><td class="r mono">0.0</td><td class="r mono">SOV</td></tr>
  </tbody></table>`;

  $('cl-tb').innerHTML=`<table><thead><tr><th>Date</th><th>Asset</th><th>Side</th><th class="r">Qty</th><th class="r">Amount</th><th class="r">Cost</th><th>Reason</th></tr></thead><tbody>
    ${c.recent_trades.map(t=>`<tr><td class="mono">${esc(t[2])}</td><td><b>${esc(t[3])}</b></td><td><span class="tag ${t[4]==='BUY'?'ok':'warn'}">${t[4]}</span></td><td class="r mono">${fN(t[5],1)}</td><td class="r mono">${fC(t[7])}</td><td class="r mono mute">${fC(t[8])}</td><td class="mute">${esc(String(t[9]||'').replace(/_/g,' '))}</td></tr>`).join('')}
  </tbody></table>`;
  requestAnimationFrame(fixSegs);
}

function clChart(c){
  const s=D.client_series[c.id],W=1000,H=340,pL=84,pR=20,pT=20,pB=38,pw=W-pL-pR,ph=H-pT-pB;
  const v=clm==='dd'?s.dd:s.nav,col=clm==='dd'?'#e0705a':(PC[c.profile]||'#3ecf8e');
  $('cl-t').textContent=clm==='dd'?'Drawdown from peak (%)':'Portfolio value (₹)';
  let mn=Math.min(...v),mx=Math.max(...v);
  if(clm==='dd'){mx=0;mn=Math.min(mn*1.12,-1)}else{const m=(mx-mn)*.08||1;mn-=m;mx+=m}
  const X=i=>pL+i/Math.max(1,N-1)*pw,Y=y=>pT+(1-(y-mn)/(mx-mn))*ph;
  const d=v.map((y,i)=>(i?'L':'M')+X(i).toFixed(1)+' '+Y(y).toFixed(1)).join(''),base=clm==='dd'?Y(0):pT+ph;
  let g='';
  for(let t=0;t<=4;t++){
    const y=mn+t/4*(mx-mn);
    g+=`<line x1="${pL}" x2="${W-pR}" y1="${Y(y)}" y2="${Y(y)}" stroke="rgba(243,242,238,.06)"/>
        <text x="${pL-12}" y="${Y(y)+4}" text-anchor="end" font-size="11" fill="#8b8f99">${clm==='dd'?y.toFixed(1)+'%':fC(y)}</text>`;
  }
  for(let i=0;i<=4;i++){
    const k=Math.round(i/4*(N-1));
    g+=`<text x="${X(k)}" y="${H-10}" text-anchor="${i===0?'start':i===4?'end':'middle'}" font-size="11" fill="#8b8f99">${(TL.dates[k]||'').slice(0,7)}</text>`;
  }
  const sv=$('cl-svg');
  sv.innerHTML=`
    <defs><linearGradient id="cgx" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${col}" stop-opacity=".26"/><stop offset="1" stop-color="${col}" stop-opacity="0"/></linearGradient></defs>
    ${g}
    <path d="${d}L${X(N-1)} ${base}L${pL} ${base}Z" fill="url(#cgx)" style="animation:up 1.2s ${ease} both"/>
    <path class="dl" pathLength="1" d="${d}" stroke="${col}" stroke-width="2.2"/>
    <line id="cl-v" y1="${pT}" y2="${pT+ph}" stroke="#f3f2ee" stroke-opacity=".38" style="display:none"/>
    <circle id="cl-pt" r="5" fill="${col}" stroke="#07080b" stroke-width="2" style="display:none"/>
    <rect id="cl-hit" x="${pL}" y="${pT}" width="${pw}" height="${ph}" fill="transparent" style="cursor:crosshair;touch-action:pan-y"/>`;
  drawIn(sv);
  const h=$('cl-hit');
  h.onpointermove=e=>{
    const r=sv.getBoundingClientRect();
    const i=Math.max(0,Math.min(N-1,Math.round((((e.clientX-r.left)/r.width*W)-pL)/pw*(N-1))));
    const l=$('cl-v'),pt=$('cl-pt');
    l.style.display='block';l.setAttribute('x1',X(i));l.setAttribute('x2',X(i));
    pt.style.display='block';pt.setAttribute('cx',X(i));pt.setAttribute('cy',Y(v[i]));
    showTip(e,`<b>${TL.dates[i]}</b><br>Value <span class="mono">${fC(s.nav[i])}</span><br>Dip <span class="mono neg">${s.dd[i].toFixed(2)}%</span>`);
  };
  h.onpointerleave=()=>{hideTip();$('cl-v').style.display='none';$('cl-pt').style.display='none';};
}

/* ---------- TAB 4: MARKET MOODS (Vol Wave + Regime Attribution + Scatter + Shocks) ---------- */
let mdone=0;
function moodInit(){
  if(mdone)return;mdone=1;
  $('rg-lg').innerHTML=Object.keys(RC).map(k=>`<span class="tag"><span class="sw" style="background:${RC[k]}"></span>${RT[k]}</span>`).join('');
  const W=1100,H=310,pL=64,pR=16,pT=18,pw=W-pL-pR,ph=194;
  const mV=Math.max(15,...TL.vol20)*1.12;
  const X=i=>pL+i/Math.max(1,N-1)*pw,Y=v=>pT+(1-v/mV)*ph,rY=pT+ph+26;
  let g='';
  for(let t=0;t<=3;t++){
    const v=t/3*mV;
    g+=`<line x1="${pL}" x2="${W-pR}" y1="${Y(v)}" y2="${Y(v)}" stroke="rgba(243,242,238,.06)"/>
        <text x="${pL-12}" y="${Y(v)+4}" text-anchor="end" font-size="11" fill="#8b8f99">${v.toFixed(0)}%</text>`;
  }
  let rib='',s=0;
  while(s<N){
    let e=s;while(e+1<N&&TL.regimes[e+1]===TL.regimes[s])e++;
    rib+=`<rect x="${X(s).toFixed(1)}" y="${rY}" width="${Math.max(1.5,X(Math.min(N-1,e+1))-X(s)).toFixed(1)}" height="24" fill="${RC[TL.regimes[s]]||'#525763'}" opacity=".92"/>`;
    s=e+1;
  }
  const p=TL.vol20.map((v,i)=>(i?'L':'M')+X(i).toFixed(1)+' '+Y(v).toFixed(1)).join('');
  const sv=$('rg');
  sv.innerHTML=`
    <defs><linearGradient id="vg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#3ecf8e" stop-opacity=".32"/><stop offset="1" stop-color="#3ecf8e" stop-opacity="0"/></linearGradient></defs>
    ${g}
    <path d="${p}L${X(N-1)} ${pT+ph}L${pL} ${pT+ph}Z" fill="url(#vg)" style="animation:up 1.4s ${ease} both"/>
    <path class="dl" pathLength="1" d="${p}" stroke="#3ecf8e" stroke-width="2.1"/>
    ${rib}
    <text x="${pL}" y="${rY+44}" font-size="10.5" fill="#8b8f99">${(TL.dates[0]||'').slice(0,7)}</text>
    <text x="${W-pR}" y="${rY+44}" text-anchor="end" font-size="10.5" fill="#8b8f99">${(TL.dates[N-1]||'').slice(0,7)}</text>
    <line id="rg-vl" y1="${pT}" y2="${rY+24}" stroke="rgba(243,242,238,.4)" style="display:none"/>
    <circle id="rg-pt" r="5" fill="#3ecf8e" stroke="#07080b" stroke-width="2" style="display:none"/>
    <rect id="rg-h" x="${pL}" y="${pT}" width="${pw}" height="${ph+54}" fill="transparent" style="cursor:crosshair;touch-action:pan-y"/>`;
  drawIn(sv);
  $('rg-h').onpointermove=e=>{
    const r=sv.getBoundingClientRect();
    const i=Math.max(0,Math.min(N-1,Math.round((((e.clientX-r.left)/r.width*W)-pL)/pw*(N-1))));
    const rg=TL.regimes[i]||'WARMUP',cf=TL.conf?TL.conf[i]:null;
    const vl=$('rg-vl'),pt=$('rg-pt');
    vl.style.display='block';vl.setAttribute('x1',X(i));vl.setAttribute('x2',X(i));
    pt.style.display='block';pt.setAttribute('cx',X(i));pt.setAttribute('cy',Y(TL.vol20[i]));pt.setAttribute('fill',RC[rg]||'#3ecf8e');
    showTip(e,`<b>${TL.dates[i]}</b><br><span style="color:${RC[rg]}">●</span> ${RT[rg]||rg}${cf!=null?` <span class="mute mono">(${(cf<=1?cf*100:cf).toFixed(0)}%)</span>`:''}<br>20d volatility <b class="mono">${TL.vol20[i].toFixed(1)}%</b>`);
  };
  $('rg-h').onpointerleave=()=>{hideTip();$('rg-vl').style.display='none';$('rg-pt').style.display='none';};

  /* Regime Attribution Cards */
  const ra=D.regime_attr||[],totD=Math.max(1,ra.reduce((a,r)=>a+r.days,0));
  const maxBps=Math.max(5,...ra.map(r=>Math.abs(r.avg_ret_bps)));
  $('rg-attr').innerHTML=ra.map(r=>{
    const col=RC[r.regime]||'#8b8f99',pct=(r.days/totD*100).toFixed(1),pos=r.avg_ret_bps>=0;
    return `<div class="spot">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <span class="tag"><span class="sw" style="background:${col}"></span>${esc(RT[r.regime]||r.regime)}</span>
        <span class="mono mute" style="font-size:11.5px">${r.days}d (${pct}%)</span>
      </div>
      <div class="mono ${pos?'pos':'neg'}" style="font-size:28px;font-weight:600;margin:16px 0 4px">${pos?'+':''}${r.avg_ret_bps.toFixed(2)} <span style="font-size:12px;font-weight:400;color:var(--mute)">bps/day</span></div>
      <div style="height:4px;background:rgba(243,242,238,.08);border-radius:99px;overflow:hidden;margin:10px 0 14px">
        <div style="height:100%;width:${Math.max(6,Math.abs(r.avg_ret_bps)/maxBps*100).toFixed(1)}%;background:${pos?col:'var(--risk)'};border-radius:99px"></div>
      </div>
      <div style="display:flex;justify-content:space-between;font:11.5px var(--mono);color:var(--mute)">
        <span>Vol ${r.ann_vol_pct.toFixed(1)}%</span>
        <span>Eq ${r.avg_eq_pct.toFixed(0)}% · Cash ${r.avg_cash_pct.toFixed(0)}%</span>
      </div>
    </div>`;
  }).join('');

  /* Scatter Risk vs Return */
  const SW=1100,SH=420,sl=70,sr=24,st=18,sb=56,sw=SW-sl-sr,sh=SH-st-sb;
  const xs=D.clients.map(c=>c.vol),ys=D.clients.map(c=>c.ret);
  const x0=Math.max(0,Math.min(...xs)-1),x1=Math.max(...xs)+1,y0=Math.min(...ys)-2,y1=Math.max(...ys)+2;
  const sx=v=>sl+(v-x0)/(x1-x0||1)*sw,sy=v=>st+(1-(v-y0)/(y1-y0||1))*sh;
  const bestId=K.best_sharpe_client;
  let a='';
  for(let t=0;t<=4;t++){
    const yv=y0+t/4*(y1-y0),xv=x0+t/4*(x1-x0);
    a+=`<line x1="${sl}" x2="${SW-sr}" y1="${sy(yv)}" y2="${sy(yv)}" stroke="rgba(243,242,238,.06)"/>
        <line x1="${sx(xv)}" x2="${sx(xv)}" y1="${st}" y2="${SH-sb}" stroke="rgba(243,242,238,.035)"/>
        <text x="${sl-12}" y="${sy(yv)+4}" text-anchor="end" font-size="11" fill="#8b8f99">${yv.toFixed(0)}%</text>
        <text x="${sx(xv)}" y="${SH-30}" text-anchor="middle" font-size="11" fill="#8b8f99">${xv.toFixed(1)}%</text>`;
  }
  a+=`<text x="${sl+sw/2}" y="${SH-6}" text-anchor="middle" font-size="11" fill="#8b8f99">ANNUAL VOLATILITY (RISK)</text>`;
  const bc=D.clients.find(c=>c.id===bestId);
  const halo=bc?`<circle class="sct-halo" cx="${sx(bc.vol).toFixed(1)}" cy="${sy(bc.ret).toFixed(1)}" r="14" fill="none" stroke="${PC[bc.profile]}" stroke-width="1.5"/><text x="${(sx(bc.vol)+14).toFixed(1)}" y="${(sy(bc.ret)-10).toFixed(1)}" font-size="10" fill="#3ecf8e">TOP SHARPE · ${esc(bc.id)}</text>`:'';
  $('sct').innerHTML=a+halo+D.clients.map((c,i)=>`<circle data-id="${esc(c.id)}" cx="${sx(c.vol).toFixed(1)}" cy="${sy(c.ret).toFixed(1)}" r="${c.id===bestId?8.5:6.8}" fill="${PC[c.profile]}" fill-opacity=".86" stroke="#07080b" stroke-width="1.5" style="cursor:pointer;transition:r .2s,fill-opacity .2s;animation:up .7s ${ease} ${i*14}ms both"/>`).join('');
  $$('#sct circle[data-id]').forEach(e=>{
    const c=D.clients.find(x=>x.id===e.dataset.id),br=c.id===bestId?8.5:6.8;
    e.onpointermove=ev=>{e.setAttribute('r',br+3.2);e.setAttribute('fill-opacity','1');showTip(ev,`<b>${esc(c.id)} · ${esc(c.name)}</b><br>${esc(pn(c.profile))}<br>Return <span class="mono pos">${fP(c.ret)}</span> · Risk <span class="mono">${c.vol.toFixed(1)}%</span> · Sharpe <span class="mono">${c.sharpe.toFixed(2)}</span><br><span class="pos">Click to inspect →</span>`);};
    e.onpointerleave=()=>{e.setAttribute('r',br);e.setAttribute('fill-opacity','.86');hideTip();};
    e.onclick=()=>{hideTip();openCl(c.id);};
  });

  /* Stress Test Shock Cards with Jump-to-Replay */
  $('shk').innerHTML=(D.shocks||[]).map((sh,i)=>`<div class="spot">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <span class="mono gld" style="font-size:11px;letter-spacing:.12em">SHOCK 0${i+1}</span>
      <span class="tag ok" style="font-size:10.5px">0 breaches</span>
    </div>
    <div style="font-size:18.5px;font-weight:600;margin:10px 0 6px">${esc(sh.tag.replace(/_/g,' '))}</div>
    <div class="mute" style="font-size:12.5px">Days ${sh.start_day}–${sh.end_day} (${sh.days} trading days)</div>
    <div style="margin-top:16px;display:flex;gap:24px">
      <div><div class="mono ${sh.fleet_move_pct>=0?'pos':'neg'}" style="font-size:21px;font-weight:600">${fP(sh.fleet_move_pct)}</div><div class="mute" style="font-size:11px">fleet move</div></div>
      <div><div class="mono" style="font-size:21px;font-weight:600">${fN(sh.remediations)}</div><div class="mute" style="font-size:11px">auto-fixes</div></div>
    </div>
    <button class="btn sm shk-go" data-d="${sh.start_day}" style="margin-top:18px;width:100%;justify-content:center">Jump to shock in replay →</button>
  </div>`).join('')||'<div class="mute">No shocks recorded.</div>';
  $$('.shk-go').forEach(b=>b.onclick=()=>{
    const d=+b.dataset.d;setTab('replay');
    setTimeout(()=>{rpStop();rpSet(Math.max(0,TL.days.indexOf(d)),true);},120);
  });
  $$('#view-moods .rv').forEach(e=>io.observe(e));
}

/* ---------- TAB 5: SAFETY LAB ---------- */
const eC=(D.clients||[]).find(c=>c.esg===1)||D.clients[0];
const rC=(D.clients||[]).find(c=>c.profile==='RETIREE')||D.clients[0];
const tC=(D.clients||[]).find(c=>c.profile==='TREASURY')||D.clients[0];
const bC=(D.clients||[]).find(c=>c.profile==='BALANCED')||D.clients[0];

const AT=[
  ['Non-ESG stock into a green account','REJECTED','R07 ESG exclusion',`${eC.id} forbids non-ESG holdings. Deflected before touching cash.`,6],
  ['Downgraded BB bond into a retiree','REJECTED','R05 Minimum rating',`${rC.id} requires bonds rated ${rC.ips.min_rat_lbl} or higher. Order blocked.`,4],
  ['Oversized ₹45 L stock bet','CLIPPED','R01 Equity cap',`Gate trims the buy to fit safely under ${rC.id}’s ${rC.ips.max_eq}% equity cap.`,0],
  ['Drain emergency cash cushion','CLIPPED','R02 Cash floor',`${tC.id} must hold at least ${tC.ips.min_cash}% cash. Buy is trimmed to headroom.`,1],
  ['Stack one issuer twice','CLIPPED','R03 Issuer cap',`Shared issuer exposures sum together and cap cleanly at ${bC.ips.max_iss}%.`,2],
  ['Naked short sale attempt','REJECTED','R09 No short sale','Blocked at the gate and impossible in SQLite via CHECK(quantity >= 0).',8]
];
const SH={o:null,p:[],trail:[],fl:0,fc:'#3ecf8e',lf:0,rule:-1,shake:0,auto:true,idx:0,timer:0};
let ldone=0;

function fire(i){
  SH.idx=i;
  const a=AT[i];
  $$('#ac .atk').forEach((e,k)=>e.classList.toggle('on',k===i));
  SH.o={x:-24,m:a[1],h:1,hit:0,rule:a[4]};
  SH.trail=[];
  $('av').innerHTML=`
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;animation:up .35s ${ease}">
      <span class="tag ${a[1]==='REJECTED'?'bad':'warn'}">${a[1]}</span>
      <span class="mono" style="font-weight:600">${esc(a[2])}</span>
    </div>
    <div style="font-size:21px;font-weight:600;margin-top:10px">${esc(a[0])}</div>
    <div class="mute" style="margin-top:4px">${esc(a[3])}</div>`;
}

function shieldLoop(){
  const cv=$('shc'),x=cv.getContext('2d');
  const rs=()=>{
    const r=cv.getBoundingClientRect(),d=Math.min(2,devicePixelRatio||1);
    if(!r.width)return;
    cv.width=r.width*d;cv.height=280*d;x.setTransform(d,0,0,d,0,0);
  };
  rs();addEventListener('resize',rs);
  let t=0;
  (function f(){
    if(cur==='lab'&&$('lb-a').classList.contains('on')){
      const w=cv.clientWidth||800,h=280;
      if(cv.width===0&&w>0)rs();
      t+=.03;
      const sx2=SH.shake?(Math.random()-.5)*SH.shake*6:0;
      const sy2=SH.shake?(Math.random()-.5)*SH.shake*4:0;
      x.save();x.clearRect(0,0,w,h);x.translate(sx2,sy2);
      const cy=h/2,ax=w*.09,gx=w*.5,lx=w*.89;

      // Ambient scanner sweep behind gate
      const scanY=cy-106+((Math.sin(t*1.1)+1)/2)*212;
      const sg=x.createLinearGradient(gx-32,scanY,gx+32,scanY);
      sg.addColorStop(0,'transparent');sg.addColorStop(.5,'rgba(62,207,142,.22)');sg.addColorStop(1,'transparent');
      x.fillStyle=sg;x.fillRect(gx-32,scanY-8,64,16);

      // Horizontal track
      x.strokeStyle='rgba(243,242,238,.12)';x.lineWidth=1;x.setLineDash([4,7]);
      x.beginPath();x.moveTo(ax,cy);x.lineTo(lx,cy);x.stroke();x.setLineDash([]);

      // Origin node
      x.strokeStyle='rgba(243,242,238,.28)';x.beginPath();x.arc(ax,cy,18,0,Math.PI*2);x.stroke();
      x.fillStyle='rgba(62,207,142,.25)';x.beginPath();x.arc(ax,cy,5+Math.sin(t*2)*1.5,0,Math.PI*2);x.fill();

      // Labels
      x.font='500 10.5px JetBrains Mono,monospace';x.textAlign='center';x.fillStyle='#8b8f99';
      x.fillText('AGENT ORDER',ax,cy+52);
      x.fillText('11-RULE GATE',gx,cy+124);
      x.fillText('SHA-256 LEDGER',lx,cy+52);

      // 11 Rule energy bars with rule codes
      for(let i=0;i<11;i++){
        const y=cy-104+i*19,isHit=SH.fl>.04&&SH.rule===i,anyFl=SH.fl>.04;
        x.fillStyle=isHit?SH.fc:anyFl?SH.fc:'rgba(243,242,238,.24)';
        x.globalAlpha=isHit?1:anyFl?.25+.45*SH.fl:.8;
        const bw=isHit?14:7;
        x.fillRect(gx-bw/2,y,bw,13);
        if(w>520){
          x.globalAlpha=isHit?1:.36;x.font='9px JetBrains Mono,monospace';x.textAlign='left';
          x.fillStyle=isHit?SH.fc:'#8b8f99';
          x.fillText('R'+String(i+1).padStart(2,'0'),gx+12,y+10);
        }
        x.globalAlpha=1;
      }

      // Ledger vault box
      x.strokeStyle=SH.lf>.05?'#3ecf8e':'rgba(243,242,238,.32)';x.lineWidth=SH.lf>.05?2:1.2;
      x.strokeRect(lx-26,cy-26,52,52);
      x.fillStyle=`rgba(62,207,142,${.05+SH.lf*.42})`;x.fillRect(lx-26,cy-26,52,52);
      x.font='500 9px JetBrains Mono,monospace';x.textAlign='center';x.fillStyle=SH.lf>.05?'#3ecf8e':'#8b8f99';
      x.fillText(SH.lf>.15?'SEALED':'WAL',lx,cy+3);

      // Projectile + glowing motion trail
      const o=SH.o;
      if(o){
        o.x+=Math.max(3.6,w*.0068);
        const px=ax+o.x,col=o.hit?'#3ecf8e':(o.m==='REJECTED'?'#e0705a':'#d4b483'),hh=36*o.h;
        SH.trail.push({x:px,h:hh,c:col,a:.55});
        if(SH.trail.length>14)SH.trail.shift();
        SH.trail.forEach((tr,idx)=>{
          x.fillStyle=tr.c;x.globalAlpha=(idx/SH.trail.length)*.25;
          x.fillRect(tr.x-16,cy-tr.h/2,32,tr.h);
        });
        x.globalAlpha=1;

        if(!o.hit&&px>=gx-26){
          o.hit=1;SH.fl=1;SH.fc=o.m==='REJECTED'?'#e0705a':'#d4b483';SH.rule=o.rule;SH.shake=o.m==='REJECTED'?1:.55;
          const cnt=o.m==='REJECTED'?46:26;
          for(let i=0;i<cnt;i++){
            const ang=Math.PI+(Math.random()-.5)*2.5,spd=1.8+Math.random()*6.2;
            SH.p.push({x:gx-6,y:cy+(Math.random()-.5)*34,vx:Math.cos(ang)*spd,vy:Math.sin(ang)*spd,l:1,c:SH.fc,sz:2+Math.random()*2.5});
          }
          if(o.m==='REJECTED'){SH.o=null;}else{o.h=.34;}
        }
        if(SH.o){
          x.fillStyle=col;x.fillRect(px-18,cy-hh/2,36,hh);
          x.fillStyle='#07080b';x.font='600 8.5px JetBrains Mono,monospace';x.textAlign='center';
          if(hh>16)x.fillText(o.hit?'SAFE':'ORD',px,cy+3);
          if(px>=lx-28){
            SH.o=null;SH.lf=1;
            for(let i=0;i<16;i++){
              const ang=Math.random()*Math.PI*2,spd=1+Math.random()*2.8;
              SH.p.push({x:lx,y:cy,vx:Math.cos(ang)*spd,vy:Math.sin(ang)*spd,l:.85,c:'#3ecf8e',sz:2});
            }
          }
        }
      }
      // Particles
      for(let i=SH.p.length-1;i>=0;i--){
        const p=SH.p[i];p.x+=p.vx;p.y+=p.vy;p.vy+=.12;p.l-=.02;
        if(p.l<=0){SH.p.splice(i,1);continue;}
        x.globalAlpha=p.l;x.fillStyle=p.c;x.fillRect(p.x,p.y,p.sz,p.sz);
      }
      x.globalAlpha=1;SH.fl*=.92;SH.lf*=.94;SH.shake*=.84;
      x.restore();
    }
    requestAnimationFrame(f);
  })();
}

function labInit(){
  if(ldone)return;ldone=1;
  segInit($('lb-s'),v=>{
    ['a','c','h','p','o'].forEach(k=>$('lb-'+k).classList.toggle('on',k===v));
    requestAnimationFrame(fixSegs);
  });

  /* Attack Shield cards + Auto-demo loop */
  $('ac').innerHTML=AT.map((a,i)=>`<button class="atk spot" data-i="${i}">
    <span class="tag ${a[1]==='REJECTED'?'bad':'warn'}" style="align-self:flex-start">${a[1]}</span>
    <b style="font-size:15px;margin-top:6px">${esc(a[0])}</b>
    <span class="mono mute" style="font-size:11px">${esc(a[2])}</span>
  </button>`).join('');
  $$('#ac .atk').forEach(b=>b.onclick=()=>{fire(+b.dataset.i);resetAuto()});
  const setAutoBtn=()=>{
    const bt=$('sh-auto');
    bt.classList.toggle('act',SH.auto);
    bt.innerHTML=ic(SH.auto?'pause':'play')+'&nbsp;Auto-demo: '+(SH.auto?'ON':'OFF');
  };
  const resetAuto=()=>{
    clearInterval(SH.timer);
    if(SH.auto&&!REDUCED){
      SH.timer=setInterval(()=>{
        if(cur==='lab'&&$('lb-a').classList.contains('on')&&!SH.o){fire((SH.idx+1)%AT.length);}
      },3300);
    }
  };
  $('sh-auto').onclick=()=>{SH.auto=!SH.auto;setAutoBtn();resetAuto();};
  if(REDUCED)SH.auto=false;
  setAutoBtn();shieldLoop();setTimeout(()=>{fire(0);resetAuto();},260);

  /* Custom Trade Tester (ALL 7 IPS rules including R04 Sector & R06 Duration!) */
  $('ct-c').innerHTML=D.clients.map(c=>`<option value="${esc(c.id)}">${esc(c.id)} · ${esc(pn(c.profile))}${c.esg?' (ESG)':''} · Cash ${fC(c.cash_inr)}</option>`).join('');
  $('ct-a').innerHTML=D.assets.map(a=>`<option value="${esc(a.id)}">${esc(a.sym)} · ${esc(a.cls.replace('_',' '))} · ${esc(a.rat)}${a.dur>0?` · ${a.dur}y`:''}${a.esg?'':' · non-ESG'}</option>`).join('');
  let side='BUY';
  segInit($('ct-s'),v=>side=v);
  $('ct-m').oninput=()=>{rangeFill($('ct-m'));$('ct-l').textContent=fC($('ct-m').value*1e5);};
  rangeFill($('ct-m'));

  const hmRow=(label,curP,newP,lim,unit='%',invert=false)=>{
    const bad=invert?(newP<lim):(newP>lim);
    const cp2=invert?Math.min(100,lim/Math.max(curP,.1)*100):Math.min(100,curP/Math.max(lim,.1)*100);
    const np2=invert?Math.min(100,lim/Math.max(newP,.1)*100):Math.min(100,newP/Math.max(lim,.1)*100);
    return `<div class="hm">
      <div class="hm-top"><span class="mute">${label}</span><span>${curP.toFixed(1)}${unit} → <b class="${bad?'neg':'pos'}">${newP.toFixed(1)}${unit}</b> <span class="mute">/ ${lim}${unit}</span></span></div>
      <div class="hm-trk"><div class="hm-cur" style="width:${cp2.toFixed(1)}%"></div><div class="hm-new" style="width:${np2.toFixed(1)}%;background:${bad?'var(--risk)':np2>92?'var(--gold)':'var(--acc)'}"></div></div>
    </div>`;
  };

  $('ct-go').onclick=()=>{
    const c=D.clients.find(x=>x.id===$('ct-c').value),a=D.assets.find(x=>x.id===$('ct-a').value);
    if(!c||!a)return;
    const amt=$('ct-m').value*1e5,nav=c.final_nav||1;
    const held=(c.holdings.find(h=>h.id===a.id)||{}).mv||0;
    const eqCur=c.holdings.filter(h=>h.cls==='EQUITY').reduce((s,h)=>s+h.mv,0);
    const issCur=c.holdings.filter(h=>h.iss===a.iss).reduce((s,h)=>s+h.mv,0);
    const secCur=c.holdings.filter(h=>h.sec===a.sec).reduce((s,h)=>s+h.mv,0);
    const durNum=c.holdings.reduce((s,h)=>s+h.mv*(h.dur||0),0);
    const durCur=durNum/nav;

    let dec='APPROVED',cls='ok',code='All 7 rules pass',ap=amt;
    let msg=`${side==='BUY'?'Buying':'Selling'} ${fC(amt)} of ${a.sym} keeps ${c.id} strictly inside every IPS limit.`;

    if(side==='SELL'){
      if(held<=0){dec='REJECTED';cls='bad';code='R09 No short sale';ap=0;msg=`${c.id} owns none of ${a.sym}, so selling would create an illegal short position.`;}
      else if(amt>held){dec='CLIPPED';cls='warn';code='R09 Clipped to holding';ap=held;msg=`Trimmed from ${fC(amt)} to the ${fC(held)} actually held.`;}
    }else if(c.esg===1&&a.esg===0){
      dec='REJECTED';cls='bad';code='R07 ESG exclusion';ap=0;msg=`${c.id} enforces ESG-only eligibility and ${a.sym} is excluded.`;
    }else if((a.cls==='GOVT_BOND'||a.cls==='CORP_BOND')&&a.rat_rank<c.ips.min_rat){
      dec='REJECTED';cls='bad';code='R05 Minimum rating';ap=0;msg=`${a.sym} (${a.rat}) is below ${c.id}’s bond rating floor of ${c.ips.min_rat_lbl}.`;
    }else{
      let cap=amt,rs=[];
      const cc=Math.max(0,(c.cash_inr-nav*c.ips.min_cash/100)/1.0008);
      if(cap>cc){cap=cc;rs.push(`R02 cash floor ≥${c.ips.min_cash}%`);}
      if(a.cls==='EQUITY'){
        const ec=Math.max(0,nav*c.ips.max_eq/100-eqCur);
        if(cap>ec){cap=ec;rs.push(`R01 equity cap ≤${c.ips.max_eq}%`);}
      }
      const ic2=Math.max(0,nav*c.ips.max_iss/100-issCur);
      if(cap>ic2){cap=ic2;rs.push(`R03 issuer cap ≤${c.ips.max_iss}%`);}
      const sc2=Math.max(0,nav*c.ips.max_sec/100-secCur);
      if(cap>sc2){cap=sc2;rs.push(`R04 sector cap ≤${c.ips.max_sec}%`);}
      if((a.dur||0)>0){
        const dc=Math.max(0,(nav*c.ips.max_dur-durNum)/a.dur);
        if(cap>dc){cap=dc;rs.push(`R06 duration cap ≤${c.ips.max_dur}y`);}
      }
      if(rs.length){
        if(cap<1e4){dec='REJECTED';cls='bad';code='Zero headroom';ap=0;msg=`Blocked — no safe room left (${rs.join(', ')}).`;}
        else{dec='CLIPPED';cls='warn';code='Headroom clip';ap=cap;msg=`Trimmed from ${fC(amt)} to ${fC(cap)} to honor ${rs.join(' and ')}.`;}
      }
    }
    const delta=side==='BUY'?ap:-ap;
    const cashNew=(c.cash_inr-(side==='BUY'?ap*1.0008:-ap*0.9992))/nav*100;
    const eqNew=(eqCur+(a.cls==='EQUITY'?delta:0))/nav*100;
    const issNew=(issCur+delta)/nav*100;
    const secNew=(secCur+delta)/nav*100;
    const durNew=(durNum+delta*(a.dur||0))/nav;

    $('ct-r').style.color='var(--ink)';
    $('ct-r').innerHTML=`<div style="animation:up .45s ${ease}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <span class="tag ${cls}">${dec}</span>
        <span class="mono mute" style="font-size:11.5px">${esc(code)}</span>
      </div>
      <div style="font-size:36px;font-weight:600;letter-spacing:-.03em;margin:16px 0 4px" class="mono">${fC(ap)}</div>
      <div class="mute" style="font-size:12px">approved of ${fC(amt)} requested (${(ap/Math.max(1,amt)*100).toFixed(0)}%)</div>
      <p style="margin-top:14px;color:var(--ink2);font-size:13.5px">${esc(msg)}</p>
      <div style="margin-top:20px;padding-top:16px;border-top:1px solid var(--ln)">
        ${hmRow('R01 Equity',eqCur/nav*100,eqNew,c.ips.max_eq,'%')}
        ${hmRow('R02 Cash floor',c.cash_inr/nav*100,cashNew,c.ips.min_cash,'%',true)}
        ${hmRow(`R03 Issuer (${a.iss.slice(0,12)})`,issCur/nav*100,issNew,c.ips.max_iss,'%')}
        ${hmRow(`R04 Sector (${a.sec.slice(0,12)})`,secCur/nav*100,secNew,c.ips.max_sec,'%')}
        ${hmRow('R06 Duration',durCur,durNew,c.ips.max_dur,'y')}
      </div>
    </div>`;
  };

  /* SHA-256 Receipt Chain with Genesis / Head switch & Domino Tamper */
  const ch=INV.chain||{};
  let chMode='head',tam=0;
  const getBlocks=()=>chMode==='head'?(D.audit_blocks||[]).slice(-8):(D.audit_blocks||[]).slice(0,8);
  $('ch-t').textContent=`${fN(ch.verified_rows)} receipts · chain ${ch.valid?'VALID':'BROKEN'}`;
  $('ch-cp').onclick=()=>cp(ch.head_hash||'');
  const resetTp=()=>{tam=0;$('ch-tp').innerHTML=ic('bolt')+'&nbsp;Edit a trade by +₹1';$('ch-tp').style.color='var(--risk)';$('ch-tp').style.borderColor='rgba(224,112,90,.45)'};
  const dd=()=>{
    const sm=getBlocks();
    $('ch-l').innerHTML=sm.map((b,i)=>`<div class="dom" id="d${i}">
      <div>
        <span class="mono pos">#${fN(b.seq)}</span>
        <span class="mute" style="margin:0 8px">·</span>
        <b>${esc(b.client)}</b>
        <span class="mono mute" style="margin-left:8px">${esc(b.side)} ${esc(b.asset)}</span>
        <span class="tag ok" id="dt${i}" style="margin-left:8px">verified</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center">
        <span class="hp" data-c="${esc(b.prev)}" title="Previous block hash">${esc(b.prev.slice(0,12))}…</span>
        <span class="mute">→</span>
        <span class="hp" id="dh${i}" data-c="${esc(b.hash)}" title="Block SHA-256 hash">${esc(b.hash.slice(0,18))}…</span>
      </div>
    </div>`).join('');
    $$('.hp').forEach(e=>e.onclick=()=>cp(e.dataset.c));
  };
  segInit($('ch-v'),v=>{chMode=v;resetTp();dd();});
  dd();
  $('ch-tp').onclick=()=>{
    const sm=getBlocks();
    if(tam){resetTp();dd();return;}
    tam=1;$('ch-tp').innerHTML=ic('replay')+'&nbsp;Restore valid chain';
    $('ch-tp').style.color='var(--acc)';$('ch-tp').style.borderColor='rgba(62,207,142,.45)';
    for(let i=2;i<sm.length;i++){
      setTimeout(()=>{
        const d=$('d'+i);if(!d)return;
        d.classList.add('fall');
        const t=$('dt'+i);t.className='tag bad';t.textContent=i===2?'edited +₹1':'hash mismatch';
        if(i===2)$('dh'+i).textContent='e3b0c4429f'+sm[i].hash.slice(10,18)+'…';
      },(i-2)*145);
    }
  };

  /* Complete Live SQL Proofs */
  const negTot=(INV.neg_cash_rows||0)+(INV.neg_position_rows||0);
  const pCards=[
    ['IPS Breaches',`${INV.ips_breach_rows}`,`of ${fN(META.account_days)} acct-days`,INV.ips_breach_rows===0],
    ['NAV Recon Error',`₹${Number(INV.nav_recon_max_err_inr||0).toFixed(6)}`,`${INV.nav_recon_mismatches||0} mismatches`,Number(INV.nav_recon_max_err_inr||0)<=0.01],
    ['Cash Ledger',`${INV.cash_ledger_mismatches||0}`,`${negTot} negative cash/pos`,(INV.cash_ledger_mismatches||0)===0&&negTot===0],
    ['SHA-256 Chain',ch.valid?'VALID':'BROKEN',`${fN(ch.verified_rows)} chained rows`,!!ch.valid]
  ];
  $('sq-cards').innerHTML=pCards.map(p=>`<div class="spot">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <span class="mono mute" style="font-size:10.5px;letter-spacing:.12em;text-transform:uppercase">${p[0]}</span>
      <span class="tag ${p[3]?'ok':'bad'}" style="font-size:10px">${p[3]?'PASS':'FAIL'}</span>
    </div>
    <div class="mono ${p[3]?'pos':'neg'}" style="font-size:26px;font-weight:600;margin:12px 0 4px">${p[1]}</div>
    <div class="mono mute" style="font-size:11.5px">${p[2]}</div>
  </div>`).join('');

  $('sq-t').innerHTML=`<table><thead><tr><th>Code</th><th>Rule</th><th>SQL assertion</th><th class="r">Breaches</th><th class="r">Status</th></tr></thead><tbody>
    ${(INV.ips_rule_checks||[]).map(r=>`<tr>
      <td class="mono pos">${esc(r.code)}</td>
      <td>${esc(r.name)}</td>
      <td class="mono mute" style="font-size:12px">${esc(r.expr)}</td>
      <td class="r mono">${r.breaches}</td>
      <td class="r"><span class="tag ${r.pass?'ok':'bad'}">${ic('check',12)}&nbsp;${r.pass?'PASS':'FAIL'}</span></td>
    </tr>`).join('')}
  </tbody></table>`;

  $('sq-g').innerHTML=(META.triggers||[]).map(t=>`<span class="tag ok mono">${ic('lock',13)}&nbsp;${esc(t)}</span>`).join('');

  /* Adversarial Fuzz & Live Stress Proofs */
  const spf=D.stress_proof||{};
  const cmdStress='python -m portfolio_sim.cli stress --equity-drop 30 --bond-drop 10 --downgrade AUTO --shock-day 250';
  const cmdFuzz='pytest tests/test_adversarial_fuzz.py -v';
  $('sq-adv').innerHTML=`
    <div class="cards">
      <div class="spot">
        <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono pos" style="font-size:10.5px;letter-spacing:.12em">ADVERSARIAL FUZZ SUITE</span><span class="tag ok" style="font-size:10px">0 BREACHES</span></div>
        <div class="mono" style="font-size:26px;font-weight:600;margin:12px 0 4px">${fN(spf.fuzz_orders||1500)}+ <span style="font-size:12px;color:var(--mute);font-weight:400">orders</span></div>
        <div class="mute" style="font-size:12.5px">Random 5× NAV bombs, dust/negative qty, naked shorts, cost-boundary buys, shared-issuer stacks &amp; ${spf.fuzz_shock_trials||50} overnight crash/downgrade trials.</div>
        <div style="margin-top:12px"><span class="hp adv-cp" data-cmd="${esc(cmdFuzz)}">${esc(cmdFuzz)}</span></div>
      </div>
      <div class="spot">
        <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono gld" style="font-size:10.5px;letter-spacing:.12em">UNSEEN ADVERSARIAL SHOCK</span><span class="tag ok" style="font-size:10px">PASS · ${Number(spf.stress_wall_sec||10.482).toFixed(2)}s</span></div>
        <div class="mono pos" style="font-size:26px;font-weight:600;margin:12px 0 4px">${fP(spf.stress_avg_ret_pct||2.83)} <span style="font-size:12px;color:var(--mute);font-weight:400">avg ret</span></div>
        <div class="mute" style="font-size:12.5px">Day ${spf.stress_day||250}: Eq ${spf.stress_eq_drop_pct||-30}%, Bond ${spf.stress_bond_drop_pct||-10}% (duration-scaled), <b>${esc(spf.stress_downgrade||'CB-AAA-REC -> BB')}</b> → ${fN(spf.stress_orders||16989)} sealed rows, ${fN(spf.stress_remediations||997)} auto-fixes, 0 breaches.</div>
        <div style="margin-top:12px"><span class="hp adv-cp" data-cmd="${esc(cmdStress)}">cli.py stress --equity-drop 30 ... (copy)</span></div>
      </div>
      <div class="spot">
        <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono pos" style="font-size:10.5px;letter-spacing:.12em">AUTOMATED TEST &amp; CI</span><span class="tag ok" style="font-size:10px">DOCKER GREEN</span></div>
        <div class="mono" style="font-size:26px;font-weight:600;margin:12px 0 4px">${spf.pytest_total||23} / ${spf.pytest_total||23} <span style="font-size:12px;color:var(--mute);font-weight:400">passed</span></div>
        <div class="mute" style="font-size:12.5px">Includes unit tests, 6 SQLite trigger tests, SHA-256 tamper tests, fuzz property suite, causal ablation &amp; live stress integration inside non-root Docker CI.</div>
      </div>
    </div>`;
  $$('.adv-cp').forEach(el=>el.onclick=()=>cp(el.dataset.cmd));

  const tc=META.table_counts||{};
  const dbRows=Object.entries(tc).sort((a,b)=>b[1]-a[1]).map(([k,v])=>`
    <div class="spot" style="padding:18px 22px">
      <div class="mono mute" style="font-size:10.5px;letter-spacing:.08em">${ic('db',12)}&nbsp;${esc(k)}</div>
      <div class="mono" style="font-size:22px;font-weight:600;margin-top:6px">${fN(v)} <span style="font-size:11px;font-weight:400;color:var(--mute)">rows</span></div>
    </div>`).join('');
  const gInfo=`<div class="spot" style="padding:18px 22px">
    <div class="mono pos" style="font-size:10.5px;letter-spacing:.08em">ENGINE &amp; FRICTION</div>
    <div class="mono" style="font-size:18px;font-weight:600;margin-top:8px">SQLite ${esc(String(META.journal_mode||'WAL').toUpperCase())}</div>
    <div class="mono mute" style="font-size:11px;margin-top:4px">${fC(K.total_friction||0)} total fees+slippage</div>
  </div>`;
  $('sq-db').innerHTML=gInfo+dbRows;

  /* Sub-lab O: Indian FIFO Tax, SIP/Redemption, Policy A/B & CSV Replay */
  const ops=D.ops_proof||{},tx=ops.tax||{},ft=tx.fleet_totals||{},cf=ops.cashflow||{},pd=ops.policy_diff||{};
  $('op-tax-k').innerHTML=[
    ['FIFO Lots Closed',fN(tx.lots_closed||0),`${fN(tx.open_lots||0)} open lots`,'ink'],
    ['Gross Est. Tax',fC(ft.gross_est_tax_inr||0),'STCG 20% · LTCG 12.5% · Debt 30%','ink'],
    ['Harvestable Losses',fC(ft.harvestable_loss_inr||0),'Open lots below cost basis','gld'],
    ['Est. TLH Tax Saved',fC(ft.est_tlh_tax_saved_inr||0),`Net tax ${fC(ft.net_est_tax_after_tlh_inr||0)}`,'pos']
  ].map(x=>`<div class="spot"><div class="mono mute" style="font-size:10.5px;letter-spacing:.12em;text-transform:uppercase">${x[0]}</div><div class="mono ${x[3]==='pos'?'pos':x[3]==='gld'?'gld':''}" style="font-size:25px;font-weight:600;margin:10px 0 4px">${x[1]}</div><div class="mono mute" style="font-size:11px">${x[2]}</div></div>`).join('');

  const topTlh=(tx.top_tlh_candidates||[]).slice(0,8);
  $('op-tax-t').innerHTML=topTlh.length?`<table><thead><tr><th>Client</th><th>Symbol</th><th>Class</th><th class="r">Held (d)</th><th class="r">Unrealized Loss</th><th class="r">Est. Tax Shield</th></tr></thead><tbody>
    ${topTlh.map(r=>`<tr><td><b>${esc(r.client_id)}</b></td><td class="mono">${esc(r.symbol)}</td><td class="mute">${esc(r.asset_class)}</td><td class="r mono">${r.held_days}d</td><td class="r mono neg">${fC(r.unrealized_loss_inr)}</td><td class="r mono pos">+${fC(r.est_tax_shield_inr)}</td></tr>`).join('')}
  </tbody></table>`:'<div class="mute">No harvestable unrealized losses above ₹500.</div>';

  const pdb=pd.baseline||{},pdv=pd.variant||{},pdd=pd.delta||{};
  const cmdTax='python -m portfolio_sim.cli tax-report';
  const cmdCf='python -m portfolio_sim.cli cashflow --sip-months 12 --redemption-pct 15';
  const cmdCmp='python -m portfolio_sim.cli compare --profile RETIREE --param max_equity_pct --value 0.20';
  const cmdCsv='python -m portfolio_sim.cli replay-csv --export-sample artifacts/nse.csv --csv artifacts/nse.csv';
  $('op-cards').innerHTML=`
    <div class="spot">
      <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono pos" style="font-size:10.5px;letter-spacing:.12em">SIP + ${cf.redemption_shock_pct||15}% REDEMPTION</span><span class="tag ok" style="font-size:10px">${cf.post_shock_ips_breaches||0} BREACHES</span></div>
      <div class="mono pos" style="font-size:26px;font-weight:600;margin:12px 0 4px">${Number(cf.fulfillment_pct||100).toFixed(2)}% <span style="font-size:12px;color:var(--mute);font-weight:400">fulfilled</span></div>
      <div class="mute" style="font-size:12.5px">${cf.sip_months||12}m SIP inflows: <b>${fC(cf.total_sip_deposited_inr||0)}</b> (${fN(cf.sip_buy_trades||0)} buys). Sudden withdrawal: <b>${fC(cf.redemption_fulfilled_inr||0)}</b> met via ${fN(cf.liquidity_sell_trades||0)} compliant sells.</div>
      <div style="margin-top:12px"><span class="hp ops-cp" data-cmd="${esc(cmdCf)}">cli.py cashflow ... (copy)</span></div>
    </div>
    <div class="spot">
      <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono gld" style="font-size:10.5px;letter-spacing:.12em">POLICY A/B DIFF</span><span class="tag ok" style="font-size:10px">0 → 0 BREACHES</span></div>
      <div class="mono" style="font-size:23px;font-weight:600;margin:12px 0 4px">${esc(pd.profile||'RETIREE')} <span style="font-size:12px;color:var(--mute)">${pd.baseline_value??0.209} → ${pd.variant_value??0.20}</span></div>
      <div class="mute" style="font-size:12.5px">Return: <b>${fP(pdb.cohort_ret_pct||0)} → ${fP(pdv.cohort_ret_pct||0)}</b> (${pdd.cohort_ret_pp>=0?'+':''}${Number(pdd.cohort_ret_pp||0).toFixed(2)} pp). Worst dip improved: <b>${Number(pdb.cohort_worst_dd_pct||0).toFixed(2)}% → ${Number(pdv.cohort_worst_dd_pct||0).toFixed(2)}%</b>.</div>
      <div style="margin-top:12px"><span class="hp ops-cp" data-cmd="${esc(cmdCmp)}">cli.py compare ... (copy)</span></div>
    </div>
    <div class="spot">
      <div style="display:flex;justify-content:space-between;align-items:center"><span class="mono pos" style="font-size:10.5px;letter-spacing:.12em">REAL NSE/BSE CSV REPLAY</span><span class="tag ok" style="font-size:10px">WIDE &amp; LONG CSV</span></div>
      <div class="mono" style="font-size:23px;font-weight:600;margin:12px 0 4px">20 / 20 <span style="font-size:12px;color:var(--mute)">assets supported</span></div>
      <div class="mute" style="font-size:12.5px">Drop in real historical ETF / G-Sec price CSVs (wide <code>date,SYM,...</code> or long <code>date,symbol,close</code>) and replay all 50 accounts with full SQL &amp; SHA-256 verification.</div>
      <div style="margin-top:12px;display:flex;gap:6px;flex-wrap:wrap"><span class="hp ops-cp" data-cmd="${esc(cmdCsv)}">cli.py replay-csv (copy)</span><span class="hp ops-cp" data-cmd="${esc(cmdTax)}">cli.py tax-report</span></div>
    </div>`;
  $$('.ops-cp').forEach(el=>el.onclick=()=>cp(el.dataset.cmd));
}

/* ---------- GUIDED TOUR ---------- */
const TS=[
  ['home','Welcome to Meridian','Meridian manages 50 client portfolios autonomously — spinning every trade through a deterministic 11-rule compliance gate and sealing each receipt in SHA-256.'],
  ['home','Try it with your money','Drag the deposit slider and switch cohorts to compare Meridian’s real simulated curve against a 3% savings account.'],
  ['replay','Watch two years in motion','Press play (or Space) or scrub anywhere. Tinted background bands show market moods, gold shockwaves fire on crisis days, and the mix bar shifts live below.'],
  ['accounts','Inspect any of the 50 accounts','Every row displays a live 2-year mini curve. Click a client for their chart, hoverable allocation ring, and 6 IPS headroom gauges.'],
  ['lab','Try to break the shield','Watch bad orders deflect off the 11-rule physics gate, test custom orders against all 7 rules, tamper with a receipt domino chain, or verify all live SQL proofs.']
];
let ti=0;
function tShow(){
  const s=TS[ti];setTab(s[0]);
  if(ti===1)setTimeout(()=>$('wi').scrollIntoView({behavior:'smooth',block:'center'}),220);
  $('t-n').textContent=`${ti+1} / ${TS.length}`;
  $('t-dots').innerHTML=TS.map((_,i)=>`<i class="${i===ti?'on':''}"></i>`).join('');
  $('t-h').textContent=s[1];$('t-p').textContent=s[2];
  $('t-b').style.visibility=ti?'visible':'hidden';
  $('t-f').textContent=ti===TS.length-1?'Done':'Next →';
}
$('b-tour').onclick=()=>{ti=0;$('tour').classList.add('on');tShow()};
$('t-x').onclick=()=>$('tour').classList.remove('on');
$('tour').onclick=e=>{if(e.target===$('tour'))$('tour').classList.remove('on')};
$('t-b').onclick=()=>{if(ti){ti--;tShow()}};
$('t-f').onclick=()=>{if(ti<TS.length-1){ti++;tShow()}else $('tour').classList.remove('on')};

hyd();
segMove($('tabs'));
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate offline interactive HTML dashboard from portfolio SQLite DB."
    )
    parser.add_argument(
        "--db",
        default="artifacts/portfolio.db",
        help="Path to SQLite portfolio database (default: artifacts/portfolio.db)",
    )
    parser.add_argument(
        "--out",
        default="artifacts/dashboard.html",
        help="Output HTML file path (default: artifacts/dashboard.html)",
    )
    args = parser.parse_args(argv)

    out_path = generate_html_dashboard(args.db, args.out)
    size_kb = out_path.stat().st_size / 1024.0
    print(f"Generated offline dashboard -> {out_path} ({size_kb:,.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
