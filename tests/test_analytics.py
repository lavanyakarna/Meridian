"""Smoke & invariant tests for quant ablation and custom stress shocks."""

from __future__ import annotations

import pathlib

from portfolio_sim.analytics import run_custom_stress, run_quant_ablation


def test_quant_ablation_zero_breaches(tmp_path: pathlib.Path) -> None:
    out_json = tmp_path / "ablation.json"
    rep = run_quant_ablation(seed=42, n_days=60, num_clients=10, json_out=out_json)
    assert out_json.exists()
    assert len(rep["strategies"]) == 4
    assert rep["strategies"][0]["ips_breaches"] == 0
    assert rep["strategies"][1]["ips_breaches"] == 0
    assert "sortino" in rep["strategies"][0]
    assert "calmar" in rep["strategies"][0]


def test_custom_adversarial_stress_zero_breaches(tmp_path: pathlib.Path) -> None:
    db = tmp_path / "stress.db"
    summary, dg_id = run_custom_stress(
        db_path=db,
        seed=42,
        n_days=70,
        num_clients=10,
        shock_day=35,
        equity_drop_pct=30.0,
        bond_drop_pct=10.0,
        downgrade_asset="AUTO",
    )
    assert dg_id is not None
    assert summary.sql_breach_rows == 0
    assert summary.max_recon_error_inr <= 0.01
    assert summary.cash_ledger_mismatch_rows == 0
    assert summary.hash_chain_valid is True