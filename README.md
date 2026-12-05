# Meridian — Autonomous Portfolio Management System

Deterministic multi-agent portfolio management across **50 distinct client accounts**, **20 multi-asset instruments**, and **504 trading days** (25,200 account-days) with **zero compliance breaches**, a tamper-evident **SQLite WAL + SHA-256 ledger**, **Indian FIFO tax-lot & TLH engine**, **SIP / redemption liquidity simulator**, **real NSE/BSE CSV replay**, and a self-contained **offline interactive HTML audit dashboard**.

---

## Quickstart (One-Command Run — ~11 s)

### Docker (Recommended)
~~~bash
docker build -t meridian . && docker run --rm meridian
~~~

### Local Python 3.13
~~~bash
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
python -m portfolio_sim.cli run --db artifacts/portfolio.db --seed 42
pytest
~~~
Open **artifacts/dashboard.html** in any browser (works fully offline).

---

## Architecture Flow

~~~text
Market Simulator (20 assets, 504d, 4 stress shocks)  <-- or real NSE/BSE CSV (--csv)
        |
        v
Causal Regime Agent (20d rolling GMM — zero lookahead)
        |
        v
Portfolio Optimizer (SLSQP + exact analytical Jacobians)
        |
        v
Deterministic 11-Rule Compliance Gate (APPROVE / CLIP / REJECT)
        |
        v
SQLite WAL Ledger (11 tables, 6 append-only triggers, SHA-256 hash chain)
        |
        +---> FIFO Tax & TLH | SIP/Redemption | Policy A/B | GMM Ablation | Stress CLI
        v
Offline Interactive Dashboard (artifacts/dashboard.html)
~~~

---

## CLI Commands

| Command | What it does |
|---|---|
| `python -m portfolio_sim.cli run --db artifacts/portfolio.db --seed 42` | Full 50x504 simulation + SQL proof tables + JSON + `artifacts/dashboard.html` |
| `python -m portfolio_sim.cli verify --db artifacts/portfolio.db` | Independently verify all SQL invariants & SHA-256 chain |
| `python -m portfolio_sim.cli sql-report --db artifacts/portfolio.db` | Print 8 analytical SQL reports |
| `python -m portfolio_sim.cli benchmark --runs 3 --seed 42` | Multi-seed throughput & latency benchmark |
| `python -m portfolio_sim.cli ablation --seed 42` | Causal GMM ablation vs. Regime-Blind vs. Passive 60/40 & 1/N |
| `python -m portfolio_sim.cli stress --equity-drop 30 --bond-drop 10 --downgrade AUTO` | Inject unseen custom crash + downgrade & verify 0 breaches |
| `python -m portfolio_sim.cli tax-report` | Indian FIFO STCG (20%) / LTCG (12.5%) & Tax-Loss Harvesting report |
| `python -m portfolio_sim.cli cashflow --sip-months 12 --redemption-pct 15` | Monthly SIP inflows + 15% simultaneous withdrawal liquidity stress |
| `python -m portfolio_sim.cli compare --profile RETIREE --param max_equity_pct --value 0.20` | Live A/B policy diff overriding any IPS rule |
| `python -m portfolio_sim.cli replay-csv --export-sample artifacts/nse.csv --csv artifacts/nse.csv` | Replay real NSE/BSE ETF/G-Sec CSV (wide or long format) |

---

## Key Verified Results

- **Performance (3-run mean, seeds 42–44, 75,600 acct-days):** 11.316 s (**9.7x speedup** from 110.151 s), 2,231.9 acct-days/s, p50 / p95 / p99 = 4.80 / 137.80 / 228.74 ms.
- **Invariants (seed 42):** 0 IPS breaches (7 SQL rules), INR 0.000000 max NAV reconciliation error, 0 cash-ledger mismatches, SHA-256 chain **VALID** (18,512 rows).
- **Causal GMM Ablation (seed 42 fleet NAV):**

| Strategy | 2Y Ret% | Sharpe | Sortino | Calmar | MaxDD% | IPS Breaches |
|---|---:|---:|---:|---:|---:|---:|
| **Meridian (Full GMM + SLSQP + Gate)** | **+11.24%** | **-0.153** | **-0.203** | **+0.819** | **-6.69%** | **0** |
| Regime-Blind (Static RISK_ON) | +7.24% | -0.545 | -0.709 | +0.531 | -6.71% | 0 |
| Passive 60/40 (Unconstrained) | -3.37% | -0.704 | -0.930 | -0.100 | -16.99% | 20,160 |
| Equal-Weight 1/N (Unconstrained) | +8.04% | -0.396 | -0.519 | +0.541 | -7.30% | N/A |

- **Unseen Stress Test (-30% equity, -10% bond, CB-AAA-REC -> BB on day 250):** 10.482 s, +2.83% avg return, **0 breaches**, 16,989 valid SHA-256 rows.
- **Indian FIFO Tax & TLH:** 14,591 closed / 1,009 open lots, INR 29.94 L harvestable losses, **INR 5.99 L est. tax shield**.
- **SIP + 15% Redemption Shock:** INR 18.28 Cr SIPs (5,100 buys), INR 16.76 Cr simultaneous withdrawals **100.00% fulfilled** (461 compliant sells), **0 breaches**.
- **Policy A/B Diff:** `RETIREE max_equity_pct` 0.209 -> 0.20 tightened worst DD from **-4.70% to -4.56%**, **0 breaches**.
- **Test Suite:** **27 / 27 pytest tests passing** (unit, SQL triggers, SHA-256 tamper detection, 1,500+ adversarial fuzz orders, 50 crash trials, ablation, custom stress, FIFO tax, SIP/redemption, policy A/B & CSV replay).

---

## Repository Structure

~~~text
yubi-challenge-portfolio/
├── .github/workflows/ci.yml   # Automated Docker build + pytest CI
├── Dockerfile                 # python:3.13-slim, non-root appuser
├── Makefile                   # Convenience targets
├── README.md                  # Architecture & run commands
├── SUBMISSION.md              # Concise <=800-word technical report
├── pyproject.toml             # Package metadata
├── requirements.lock          # 18 strictly pinned dependencies
├── sql/
│   ├── schema_sqlite.sql      # 11 tables, CHECK constraints, 6 append-only triggers
│   └── analytics_queries.sql  # 8 ANSI-safe analytical queries
├── src/portfolio_sim/
│   ├── models.py              # Pydantic v2 domain models
│   ├── simulator.py           # Deterministic 20-asset, 50-client market generator
│   ├── agents.py              # Causal GMM RegimeAgent & analytical SLSQP optimizer
│   ├── compliance_gate.py     # 11-rule deterministic pre-trade gate & remediation
│   ├── ledger.py              # SQLite WAL ledger & SHA-256 hash chain
│   ├── engine.py              # Daily simulation loop & invariant checks
│   ├── analytics.py           # GMM ablation, benchmarks & live custom stress engine
│   ├── tax.py                 # Indian FIFO tax-lot ledger & TLH scanner
│   ├── extensions.py          # Policy A/B diff, SIP/redemption stress & CSV replay
│   ├── report.py              # Offline interactive HTML dashboard generator
│   └── cli.py                 # CLI entrypoint (10 subcommands)
└── tests/                     # 27 automated unit, invariant & adversarial fuzz tests
~~~