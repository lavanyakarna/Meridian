# Meridian - Autonomous Portfolio Management System

[![Live Dashboard](https://img.shields.io/badge/Live_Dashboard-Vercel-10b981?style=for-the-badge)](https://meridian-seven-liard.vercel.app/)
[![CI](https://img.shields.io/github/actions/workflow/status/lavanyakarna/yubi-challenge-portfolio/ci.yml?branch=master&style=for-the-badge&label=Meridian%20CI)](https://github.com/lavanyakarna/yubi-challenge-portfolio/actions)
[![Tests](https://img.shields.io/badge/pytest-27%2F27_passing-10b981?style=for-the-badge)](tests/)
[![Breaches](https://img.shields.io/badge/IPS_Breaches-0%20%2F%2075%2C600-10b981?style=for-the-badge)](sql/analytics_queries.sql)

<p align="center">
  <a href="https://meridian-seven-liard.vercel.app/">
    <img src="docs/screenshots/01-intro.png" alt="Meridian Opening Screen" width="100%" />
  </a>
</p>

<div align="center">

### [🚀 Launch Live Interactive Dashboard → `meridian-seven-liard.vercel.app`](https://meridian-seven-liard.vercel.app/)

[![Open Live App](https://img.shields.io/badge/▶%20OPEN%20LIVE%20DASHBOARD-meridian--seven--liard.vercel.app-10b981?style=for-the-badge)](https://meridian-seven-liard.vercel.app/)
[![Backup Mirror](https://img.shields.io/badge/GitHub%20Pages%20Mirror-Live-0f172a?style=for-the-badge)](https://lavanyakarna.github.io/yubi-challenge-portfolio/)

<sub><i>Self-contained single-file dashboard · works online or offline via <code>artifacts/dashboard.html</code></i></sub>

</div>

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

## Dashboard Gallery

<p align="center">
  <img src="docs/screenshots/02-hero-globe.png" alt="Meridian Overview Hero and 3D Globe" width="100%" />
  <br /><sub><b>Overview Hero</b> — Live SQL & SHA-256 telemetry ticker with interactive 3D Meridian cohort sphere</sub>
</p>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/03-kpis-pipeline.png" alt="Fleet KPIs and Five-Agent Pipeline" width="100%" /><br />
      <sub><b>Fleet KPIs &amp; 5-Agent Pipeline</b> — ₹93.47 Cr ending value, 0 breaches, live packet flow</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/04-wealth-simulator.png" alt="Interactive What-If Wealth Simulator" width="100%" /><br />
      <sub><b>What-If Wealth Simulator</b> — Interactive deposit slider vs. 3% savings baseline</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/05-replay-motion.png" alt="504-Day 2-Year Replay" width="100%" /><br />
      <sub><b>504-Day Replay in Motion</b> — Play/scrub across all 5 cohorts, regimes &amp; crisis pulses</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/06-replay-comparison.png" alt="Trade Histogram and Cohort Comparison" width="100%" /><br />
      <sub><b>Daily Trade Activity &amp; Cohort Comparison</b> — Live fleet mix, diverging bars &amp; Ablation tab</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/07-accounts-directory.png" alt="All 50 Client Accounts Directory" width="100%" /><br />
      <sub><b>50-Account Directory</b> — Search, filter, CSV export &amp; live 2-year mini sparklines</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/08-market-moods-wave.png" alt="Causal GMM Market Moods Volatility Wave" width="100%" /><br />
      <sub><b>Causal GMM Market Moods</b> — Zero-lookahead 20d volatility wave &amp; regime confidence</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/09-regime-attribution.png" alt="Regime Attribution Cards" width="100%" /><br />
      <sub><b>Regime Attribution</b> — Daily bps return, realized vol &amp; equity/cash mix per detected mood</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/10-risk-return-map.png" alt="50-Account Risk vs Return Scatter Map" width="100%" /><br />
      <sub><b>Risk vs. Return Map</b> — All 50 portfolios mapped with top-Sharpe pulsing halo (CLT-050)</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/11-risk-return-tooltip.png" alt="Interactive Client Scatter Tooltip" width="100%" /><br />
      <sub><b>Client Hover &amp; Drill-Down</b> — Click any bubble to inspect holdings &amp; headroom rings</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/12-crisis-shocks.png" alt="Four Injected Crisis Shocks" width="100%" /><br />
      <sub><b>Crisis Stress Shocks</b> — All 4 injected shocks survived with 0 compliance breaches</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/13-safety-lab-gate.png" alt="Safety Lab 11-Rule Physics Compliance Gate" width="100%" /><br />
      <sub><b>Safety Lab (5 Tabs)</b> — Interactive 11-rule physics gate, Trade Tester, SHA-256, SQL &amp; Tax/Ops</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/14-guided-tour.png" alt="Interactive 5-Step Guided Tour" width="100%" /><br />
      <sub><b>Built-In Guided Tour</b> — 5-step interactive walkthrough for reviewers &amp; non-technical users</sub>
    </td>
  </tr>
</table>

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
Offline Interactive Dashboard (artifacts/dashboard.html -> GitHub Pages docs/index.html)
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
├── README.md                  # Architecture, screenshots & live demo link
├── SUBMISSION.md              # Concise <=800-word technical report
├── docs/
│   ├── index.html             # Live GitHub Pages interactive dashboard
│   └── screenshots/           # 14 verified dashboard screenshots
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
