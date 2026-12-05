"""Unit & invariant tests for FIFO tax engine, policy A/B diff, SIP/redemption & CSV replay."""

from __future__ import annotations

import pathlib

from portfolio_sim.engine import run_simulation
from portfolio_sim.extensions import (
    export_sample_prices_csv,
    run_cashflow_stress,
    run_csv_replay,
    run_policy_ab_diff,
)
from portfolio_sim.tax import compute_tax_report


def test_fifo_tax_report_and_tlh(tmp_path: pathlib.Path) -> None:
    db = tmp_path / "sim.db"
    run_simulation(db, seed=42, n_days=60, num_clients=10)
    out = tmp_path / "tax.json"
    rep = compute_tax_report(db_path=db, json_out=out)
    assert out.exists()
    assert rep["clients"] == 10
    assert rep["lots_closed"] >= 0
    assert rep["open_lots"] > 0
    assert rep["fleet_totals"]["gross_est_tax_inr"] >= 0.0
    assert rep["fleet_totals"]["est_tlh_tax_saved_inr"] <= rep["fleet_totals"]["gross_est_tax_inr"] + 1e-6


def test_policy_ab_diff_zero_breaches(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "diff.json"
    rep = run_policy_ab_diff(
        profile="RETIREE",
        param="max_equity_pct",
        new_value=0.18,
        seed=42,
        n_days=60,
        num_clients=10,
        json_out=out,
    )
    assert out.exists()
    assert rep["affected_clients"] > 0
    assert rep["baseline"]["breaches"] == 0
    assert rep["variant"]["breaches"] == 0


def test_sip_and_15pct_redemption_shock_zero_breaches(tmp_path: pathlib.Path) -> None:
    db = tmp_path / "sim.db"
    run_simulation(db, seed=42, n_days=45, num_clients=50)
    out = tmp_path / "cf.json"
    rep = run_cashflow_stress(
        db_path=db,
        sip_months=6,
        sip_pct_of_nav=1.5,
        redemption_pct=15.0,
        seed=42,
        json_out=out,
    )
    assert out.exists()
    assert rep["fulfillment_pct"] >= 99.9
    assert rep["post_shock_ips_breaches"] == 0


def test_csv_market_replay_zero_breaches(tmp_path: pathlib.Path) -> None:
    csv_p = export_sample_prices_csv(tmp_path / "nse_sample.csv", seed=99, n_days=50)
    db = tmp_path / "csv.db"
    summary, n_days, matched = run_csv_replay(csv_p, db_path=db, num_clients=10, seed=42)
    assert n_days == 50
    assert matched == 20
    assert summary.sql_breach_rows == 0
    assert summary.max_recon_error_inr <= 0.01
    assert summary.cash_ledger_mismatch_rows == 0
    assert summary.hash_chain_valid is True