"""Command-line interface for the Autonomous Portfolio Management System."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import platform
import sys
from typing import Any

import numpy as np

from portfolio_sim.analytics import print_ablation_table, run_custom_stress, run_quant_ablation
from portfolio_sim.extensions import (
    export_sample_prices_csv, print_cashflow_report, print_policy_diff,
    run_cashflow_stress, run_csv_replay, run_policy_ab_diff,
)
from portfolio_sim.tax import compute_tax_report, print_tax_report
from portfolio_sim.engine import SimulationSummary, run_simulation
from portfolio_sim.ledger import PortfolioLedger
from portfolio_sim.report import generate_html_dashboard
from portfolio_sim.simulator import DEFAULT_NUM_CLIENTS, DEFAULT_TRADING_DAYS


def _remove_db_files(db_path: pathlib.Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = pathlib.Path(f"{db_path}{suffix}")
        if target.exists():
            target.unlink()


def _print_table(title: str, rows: list[dict[str, Any]], columns: list[tuple[str, str]]) -> None:
    """Render a clean, fixed-width ASCII table with zero external dependencies."""
    print(f"\n--- {title} ---")
    if not rows:
        print("  (0 rows)")
        return

    widths: list[int] = []
    formatted_rows: list[list[str]] = []
    for key, header in columns:
        widths.append(len(header))

    for row in rows:
        vals: list[str] = []
        for idx, (key, _) in enumerate(columns):
            raw = row.get(key, "")
            if isinstance(raw, float):
                cell = f"{raw:,.2f}"
            elif isinstance(raw, int):
                cell = f"{raw:,}"
            else:
                cell = str(raw)
            vals.append(cell)
            widths[idx] = max(widths[idx], len(cell))
        formatted_rows.append(vals)

    header_line = " | ".join(h.ljust(widths[i]) for i, (_, h) in enumerate(columns))
    sep_line = "-+-".join("-" * widths[i] for i in range(len(columns)))
    print(f"  {header_line}")
    print(f"  {sep_line}")
    for vals in formatted_rows:
        line = " | ".join(
            vals[i].rjust(widths[i]) if isinstance(rows[0].get(columns[i][0]), (int, float))
            else vals[i].ljust(widths[i])
            for i in range(len(columns))
        )
        print(f"  {line}")


def _print_summary(s: SimulationSummary) -> None:
    print("\n========================================================================")
    print("  AUTONOMOUS PORTFOLIO MANAGEMENT SYSTEM — 2-YEAR SIMULATION SUMMARY")
    print("========================================================================")
    print(f"  Seed / Horizon      : seed={s.seed} | {s.num_clients} clients x {s.num_days} days = {s.account_days:,} account-days")
    print(f"  Database (WAL)      : {s.db_path}")
    print(f"  Wall-Clock Runtime  : {s.wall_time_sec:.3f} s  ({s.account_days_per_sec:,.1f} account-days/sec)")
    print(f"  Daily Latency (ms)  : p50={s.day_latency_p50_ms:.2f} | p95={s.day_latency_p95_ms:.2f} | p99={s.day_latency_p99_ms:.2f}")
    print(f"  Orders Evaluated    : {s.orders_total:,}  (approved={s.orders_approved:,}, clipped={s.orders_clipped:,}, rejected={s.orders_rejected:,})")
    print(f"  Passive Remediations: {s.remediation_orders:,}  |  Trades Executed: {s.trades_executed:,}")
    print(f"  Portfolio Metrics   : avg_return={s.avg_return_pct:+.2f}% | avg_sharpe={s.avg_sharpe:.2f} | worst_max_dd={s.worst_drawdown_pct:.2f}%")
    print("------------------------------------------------------------------------")
    print(f"  [INVARIANT] SQL IPS Breach Rows         : {s.sql_breach_rows}   ({'PASS' if s.sql_breach_rows == 0 else 'FAIL'})")
    print(f"  [INVARIANT] Max NAV Recon Error (INR)   : {s.max_recon_error_inr:.6f}   ({'PASS' if s.max_recon_error_inr <= 0.01 else 'FAIL'})")
    print(f"  [INVARIANT] Cash Ledger Mismatch Rows   : {s.cash_ledger_mismatch_rows}   ({'PASS' if s.cash_ledger_mismatch_rows == 0 else 'FAIL'})")
    print(f"  [INVARIANT] SHA-256 Audit Hash Chain    : {'VALID' if s.hash_chain_valid else 'BROKEN'} ({s.hash_chain_rows:,} rows)")
    print("========================================================================")


def _print_sql_reports(db_path: pathlib.Path, top_n: int = 10) -> None:
    with PortfolioLedger(db_path) as ledger:
        profile_rows = ledger.run_named_query("profile_risk_summary")
        _print_table(
            "SQL Report 1: Performance & Risk by Investor Profile (50 Accounts)",
            profile_rows,
            [
                ("profile_type", "Profile"),
                ("accounts", "Accts"),
                ("avg_return_pct", "Avg Ret %"),
                ("worst_max_dd_pct", "Worst DD %"),
                ("avg_equity_pct", "Avg Eq %"),
                ("avg_cash_pct", "Avg Cash %"),
                ("avg_duration_yrs", "Avg Dur(y)"),
            ],
        )

        gate_rows = ledger.run_named_query("compliance_gate_breakdown")
        _print_table(
            "SQL Report 2: Pre-Trade Compliance Gate Decisions (by Rule Code)",
            gate_rows[:12],
            [
                ("decision", "Decision"),
                ("rule_codes", "Rule Codes"),
                ("order_count", "Orders"),
                ("pct_of_total", "% Total"),
                ("avg_clip_reduction_pct", "Avg Clip %"),
            ],
        )

        regime_rows = ledger.get_enriched_regime_attribution()
        _print_table(
            "SQL Report 3: Attribution by ML-Detected Market Regime",
            regime_rows,
            [
                ("regime_label", "Regime"),
                ("trading_days", "Days"),
                ("avg_daily_ret_bps", "Avg Ret(bps)"),
                ("ann_vol_pct", "Ann Vol %"),
                ("avg_equity_pct", "Avg Eq %"),
                ("avg_cash_pct", "Avg Cash %"),
                ("gated_orders", "Gated Ord"),
            ],
        )

        lb = ledger.get_enriched_client_leaderboard()
        lb_sorted = sorted(lb, key=lambda r: r["sharpe_ratio"], reverse=True)
        _print_table(
            f"SQL Report 4: Top {top_n} Client Accounts (by Sharpe Ratio)",
            lb_sorted[:top_n],
            [
                ("client_id", "Client"),
                ("profile_type", "Profile"),
                ("total_return_pct", "Ret %"),
                ("ann_vol_pct", "Vol %"),
                ("sharpe_ratio", "Sharpe"),
                ("max_drawdown_pct", "Max DD %"),
                ("trade_count", "Trades"),
                ("turnover_ratio", "Turn(x)"),
                ("clipped_orders", "Clip"),
                ("rejected_orders", "Rej"),
            ],
        )


def cmd_run(args: argparse.Namespace) -> int:
    db_path = pathlib.Path(args.db)
    if args.fresh:
        _remove_db_files(db_path)

    summary = run_simulation(
        db_path=db_path,
        seed=args.seed,
        n_days=args.days,
        num_clients=args.clients,
        inject_shocks=not args.no_shocks,
    )
    _print_summary(summary)

    if not args.quiet_reports:
        _print_sql_reports(db_path, top_n=args.top_n)

    if args.json_out:
        out_path = pathlib.Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(dataclasses.asdict(summary), indent=2), encoding="utf-8")
        print(f"\nSaved JSON summary -> {out_path}")

    if args.html_out:
        dash_path = generate_html_dashboard(db_path, args.html_out)
        print(f"Saved HTML dashboard -> {dash_path}")

    all_ok = (
        summary.sql_breach_rows == 0
        and summary.max_recon_error_inr <= 0.01
        and summary.cash_ledger_mismatch_rows == 0
        and summary.hash_chain_valid
    )
    return 0 if all_ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    db_path = pathlib.Path(args.db)
    if not db_path.exists():
        print(f"ERROR: Database not found: {db_path}", file=sys.stderr)
        return 2

    with PortfolioLedger(db_path) as ledger:
        breaches = ledger.run_named_query("zero_breach_proof")
        recon = ledger.run_named_query("accounting_reconciliation")[0]
        cash_mm = ledger.run_named_query("cash_ledger_reconciliation")
        chain = ledger.verify_hash_chain()

    neg_cash = 0
    neg_pos = 0
    with PortfolioLedger(db_path) as ledger:
        neg_cash = int(
            ledger.conn.execute(
                "SELECT COUNT(*) FROM cash_ledger WHERE balance_after_inr < 0"
            ).fetchone()[0]
        )
        neg_pos = int(
            ledger.conn.execute(
                "SELECT COUNT(*) FROM positions WHERE quantity < 0"
            ).fetchone()[0]
        )

    max_err = float(recon["max_abs_error_inr"] or 0.0)
    print(f"\n=== INDEPENDENT AUDIT VERIFICATION ({db_path}) ===")
    print(f"  Snapshots verified          : {int(recon['total_snapshots']):,}")
    print(f"  IPS compliance breaches     : {len(breaches)}")
    print(f"  NAV recon mismatched rows   : {int(recon['mismatched_rows'] or 0)} (max err INR {max_err:.6f})")
    print(f"  Double-entry cash mismatches: {len(cash_mm)}")
    print(f"  Negative cash rows          : {neg_cash}")
    print(f"  Negative position rows      : {neg_pos}")
    print(f"  SHA-256 hash chain          : {'VALID' if chain.valid else 'BROKEN'} ({chain.verified_rows:,}/{chain.total_rows:,} rows)")
    if chain.head_hash:
        print(f"  Chain head SHA-256          : {chain.head_hash}")
    if not chain.valid:
        print(f"  FAILURE DETAIL              : {chain.failure_reason}")

    ok = (
        len(breaches) == 0
        and int(recon["mismatched_rows"] or 0) == 0
        and len(cash_mm) == 0
        and neg_cash == 0
        and neg_pos == 0
        and chain.valid
    )
    print(f"  OVERALL VERDICT             : {'ALL INVARIANTS PASS' if ok else 'INVARIANT FAILURE'}")
    return 0 if ok else 1


def cmd_sql_report(args: argparse.Namespace) -> int:
    db_path = pathlib.Path(args.db)
    if not db_path.exists():
        print(f"ERROR: Database not found: {db_path}", file=sys.stderr)
        return 2
    _print_sql_reports(db_path, top_n=args.top_n)
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    print("\n=== MULTI-RUN PERFORMANCE BENCHMARK ===")
    print(f"  OS / Platform : {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"  Python        : {platform.python_version()} | Logical CPUs: {os.cpu_count()}")
    print(f"  Workload      : {args.clients} clients x {args.days} days ({args.clients * args.days:,} account-days/run) x {args.runs} runs")

    times: list[float] = []
    tps: list[float] = []
    p50s: list[float] = []
    p95s: list[float] = []
    p99s: list[float] = []
    total_breaches = 0

    for i in range(args.runs):
        seed_i = args.seed + i
        bench_db = pathlib.Path(f"artifacts/bench_run_{i}.db")
        _remove_db_files(bench_db)
        s = run_simulation(
            db_path=bench_db,
            seed=seed_i,
            n_days=args.days,
            num_clients=args.clients,
        )
        _remove_db_files(bench_db)
        times.append(s.wall_time_sec)
        tps.append(s.account_days_per_sec)
        p50s.append(s.day_latency_p50_ms)
        p95s.append(s.day_latency_p95_ms)
        p99s.append(s.day_latency_p99_ms)
        total_breaches += s.sql_breach_rows
        print(
            f"  Run {i + 1} (seed={seed_i}): {s.wall_time_sec:.3f}s | "
            f"{s.account_days_per_sec:,.1f} acct-days/s | "
            f"p50={s.day_latency_p50_ms:.2f}ms p95={s.day_latency_p95_ms:.2f}ms p99={s.day_latency_p99_ms:.2f}ms | "
            f"orders={s.orders_total} | breaches={s.sql_breach_rows} | ret={s.avg_return_pct:+.2f}%"
        )

    print("------------------------------------------------------------------------")
    print(f"  Wall time (s)   : min={min(times):.3f} | mean={float(np.mean(times)):.3f} | max={max(times):.3f}")
    print(f"  Throughput      : mean={float(np.mean(tps)):,.1f} account-days/sec")
    print(f"  Daily latency   : mean_p50={float(np.mean(p50s)):.2f}ms | mean_p95={float(np.mean(p95s)):.2f}ms | mean_p99={float(np.mean(p99s)):.2f}ms")
    print(f"  Total breaches  : {total_breaches} across {args.runs * args.clients * args.days:,} account-days")
    return 0 if total_breaches == 0 else 1



def cmd_ablation(args: argparse.Namespace) -> int:
    report = run_quant_ablation(
        seed=args.seed,
        n_days=args.days,
        num_clients=args.clients,
        json_out=args.json_out,
    )
    print_ablation_table(report)
    if args.json_out:
        print(f"Saved ablation JSON -> {args.json_out}")
    ok = all(r["ips_breaches"] == 0 for r in report["strategies"][:2])
    return 0 if ok else 1


def cmd_stress(args: argparse.Namespace) -> int:
    summary, dg_id = run_custom_stress(
        db_path=args.db,
        seed=args.seed,
        n_days=args.days,
        num_clients=args.clients,
        shock_day=args.shock_day,
        equity_drop_pct=args.equity_drop,
        bond_drop_pct=args.bond_drop,
        downgrade_asset=args.downgrade,
    )
    print(
        f"\n=== CUSTOM STRESS SHOCK (day={args.shock_day}, eq=-{abs(args.equity_drop):.1f}%, "
        f"bond=-{abs(args.bond_drop):.1f}%, downgrade={dg_id or 'NONE'}) ==="
    )
    _print_summary(summary)
    if args.html_out:
        dash = generate_html_dashboard(args.db, args.html_out)
        print(f"Saved stress HTML dashboard -> {dash}")
    ok = (
        summary.sql_breach_rows == 0
        and summary.max_recon_error_inr <= 0.01
        and summary.cash_ledger_mismatch_rows == 0
        and summary.hash_chain_valid
    )
    return 0 if ok else 1


def cmd_tax_report(args: argparse.Namespace) -> int:
    rep = compute_tax_report(db_path=args.db, json_out=args.json_out)
    print_tax_report(rep)
    if args.json_out:
        print(f"Saved tax report JSON -> {args.json_out}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    rep = run_policy_ab_diff(
        profile=args.profile,
        param=args.param,
        new_value=args.value,
        seed=args.seed,
        n_days=args.days,
        num_clients=args.clients,
        json_out=args.json_out,
    )
    print_policy_diff(rep)
    if args.json_out:
        print(f"Saved policy diff JSON -> {args.json_out}")
    return 0 if (rep["baseline"]["breaches"] == 0 and rep["variant"]["breaches"] == 0) else 1


def cmd_cashflow(args: argparse.Namespace) -> int:
    rep = run_cashflow_stress(
        db_path=args.db,
        sip_months=args.sip_months,
        sip_pct_of_nav=args.sip_pct,
        redemption_pct=args.redemption_pct,
        seed=args.seed,
        json_out=args.json_out,
    )
    print_cashflow_report(rep)
    if args.json_out:
        print(f"Saved cashflow JSON -> {args.json_out}")
    return 0 if rep["post_shock_ips_breaches"] == 0 else 1


def cmd_replay_csv(args: argparse.Namespace) -> int:
    csv_p = args.csv
    if args.export_sample:
        out_csv = export_sample_prices_csv(args.export_sample, seed=args.seed, n_days=args.days)
        print(f"Exported sample wide-format CSV -> {out_csv}")
        if not csv_p:
            return 0
    if not csv_p:
        raise SystemExit("Provide --csv <path> or --export-sample <path>")
    summary, n_days, matched = run_csv_replay(
        csv_path=csv_p, db_path=args.db, num_clients=args.clients, seed=args.seed
    )
    print(f"\n=== REAL CSV MARKET REPLAY ({csv_p}: {n_days} days, {matched} assets matched) ===")
    _print_summary(summary)
    if args.html_out:
        dash = generate_html_dashboard(args.db, args.html_out)
        print(f"Saved CSV replay HTML dashboard -> {dash}")
    ok = (
        summary.sql_breach_rows == 0
        and summary.max_recon_error_inr <= 0.01
        and summary.cash_ledger_mismatch_rows == 0
        and summary.hash_chain_valid
    )
    return 0 if ok else 1

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="portfolio-sim",
        description="Autonomous Multi-Agent Portfolio Management System (50 accounts, 2 years)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run full simulation and print SQL compliance/performance reports")
    p_run.add_argument("--db", default="artifacts/portfolio.db", help="SQLite DB path")
    p_run.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    p_run.add_argument("--days", type=int, default=DEFAULT_TRADING_DAYS, help="Number of trading days")
    p_run.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Number of client accounts")
    p_run.add_argument("--no-shocks", action="store_true", help="Disable injected stress shocks")
    p_run.add_argument("--fresh", action="store_true", default=True, help="Recreate DB cleanly before run")
    p_run.add_argument("--quiet-reports", action="store_true", help="Skip printing SQL analytical tables")
    p_run.add_argument("--top-n", type=int, default=10, help="Rows shown in top-clients leaderboard")
    p_run.add_argument("--json-out", default="artifacts/summary.json", help="Save JSON summary path")
    p_run.add_argument("--html-out", default="artifacts/dashboard.html", help="Save offline HTML dashboard path")
    p_run.set_defaults(func=cmd_run)

    p_ver = sub.add_parser("verify", help="Independently verify all SQL invariants & SHA-256 hash chain")
    p_ver.add_argument("--db", default="artifacts/portfolio.db", help="SQLite DB path")
    p_ver.set_defaults(func=cmd_verify)

    p_rep = sub.add_parser("sql-report", help="Print analytical SQL reports from an existing database")
    p_rep.add_argument("--db", default="artifacts/portfolio.db", help="SQLite DB path")
    p_rep.add_argument("--top-n", type=int, default=10, help="Rows shown in top-clients leaderboard")
    p_rep.set_defaults(func=cmd_sql_report)

    p_ben = sub.add_parser("benchmark", help="Run multi-seed performance benchmark")
    p_ben.add_argument("--runs", type=int, default=3, help="Number of benchmark runs")
    p_ben.add_argument("--seed", type=int, default=42, help="Starting RNG seed")
    p_ben.add_argument("--days", type=int, default=DEFAULT_TRADING_DAYS, help="Trading days per run")
    p_ben.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Clients per run")
    p_ben.set_defaults(func=cmd_benchmark)

    p_ab = sub.add_parser("ablation", help="Compare GMM regime model vs regime-blind & passive 60/40, 1/N benchmarks")
    p_ab.add_argument("--seed", type=int, default=42, help="RNG seed")
    p_ab.add_argument("--days", type=int, default=DEFAULT_TRADING_DAYS, help="Trading days")
    p_ab.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Number of clients")
    p_ab.add_argument("--json-out", default="artifacts/ablation.json", help="Save ablation JSON path")
    p_ab.set_defaults(func=cmd_ablation)

    p_st = sub.add_parser("stress", help="Inject an unseen custom adversarial market shock & verify 0 breaches")
    p_st.add_argument("--db", default="artifacts/stress.db", help="Output SQLite DB path")
    p_st.add_argument("--seed", type=int, default=42, help="RNG seed")
    p_st.add_argument("--days", type=int, default=DEFAULT_TRADING_DAYS, help="Trading days")
    p_st.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Number of clients")
    p_st.add_argument("--shock-day", type=int, default=250, help="Trading day to inject shock")
    p_st.add_argument("--equity-drop", type=float, default=25.0, help="Overnight equity crash (%)")
    p_st.add_argument("--bond-drop", type=float, default=8.0, help="Duration-scaled bond drop (%)")
    p_st.add_argument("--downgrade", default="AUTO", help="Bond ID/symbol to downgrade to BB, AUTO, or NONE")
    p_st.add_argument("--html-out", default="", help="Optional HTML dashboard output path")
    p_st.set_defaults(func=cmd_stress)

    p_tx = sub.add_parser("tax-report", help="Compute Indian FIFO STCG/LTCG & unrealized Tax-Loss Harvesting report")
    p_tx.add_argument("--db", default="artifacts/portfolio.db", help="SQLite DB path")
    p_tx.add_argument("--json-out", default="artifacts/tax_report.json", help="Save JSON path")
    p_tx.set_defaults(func=cmd_tax_report)

    p_cp = sub.add_parser("compare", help="Run A/B policy diff overriding one IPS constraint on a cohort")
    p_cp.add_argument("--profile", default="RETIREE", help="Cohort (RETIREE, ESG_CORE, BALANCED, TREASURY, GROWTH_HNI, ALL)")
    p_cp.add_argument("--param", default="max_equity_pct", help="IPS field to override")
    p_cp.add_argument("--value", type=float, default=0.20, help="New override value (e.g. 0.20 for 20%%)")
    p_cp.add_argument("--seed", type=int, default=42, help="RNG seed")
    p_cp.add_argument("--days", type=int, default=DEFAULT_TRADING_DAYS, help="Trading days")
    p_cp.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Clients")
    p_cp.add_argument("--json-out", default="artifacts/policy_diff.json", help="Save JSON path")
    p_cp.set_defaults(func=cmd_compare)

    p_cf = sub.add_parser("cashflow", help="Simulate monthly SIP deposits & sudden redemption liquidity shock")
    p_cf.add_argument("--db", default="artifacts/portfolio.db", help="Starting SQLite DB path")
    p_cf.add_argument("--sip-months", type=int, default=12, help="Number of monthly SIP inflow cycles")
    p_cf.add_argument("--sip-pct", type=float, default=1.5, help="Monthly SIP inflow (% of NAV)")
    p_cf.add_argument("--redemption-pct", type=float, default=15.0, help="Sudden withdrawal shock (% of NAV)")
    p_cf.add_argument("--seed", type=int, default=42, help="RNG seed")
    p_cf.add_argument("--json-out", default="artifacts/cashflow_stress.json", help="Save JSON path")
    p_cf.set_defaults(func=cmd_cashflow)

    p_cv = sub.add_parser("replay-csv", help="Replay real NSE/BSE ETF & bond historical prices from CSV")
    p_cv.add_argument("--csv", default="", help="Input CSV path (wide date,SYM1,... or long date,symbol,close)")
    p_cv.add_argument("--export-sample", default="", help="Export a ready-to-edit CSV template")
    p_cv.add_argument("--db", default="artifacts/csv_replay.db", help="Output SQLite DB path")
    p_cv.add_argument("--days", type=int, default=120, help="Days when exporting sample CSV")
    p_cv.add_argument("--clients", type=int, default=DEFAULT_NUM_CLIENTS, help="Clients")
    p_cv.add_argument("--seed", type=int, default=42, help="RNG seed")
    p_cv.add_argument("--html-out", default="", help="Optional HTML dashboard output path")
    p_cv.set_defaults(func=cmd_replay_csv)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()