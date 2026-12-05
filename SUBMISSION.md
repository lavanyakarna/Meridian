Submission Header: Problem 5 – Autonomous Portfolio Management System (Meridian)
Candidate Name: Lavanya Karna
Institution & Roll Identifier: Vellore Institute of Technology, Bhopal | 23BAI10088
GitHub Repository Link: https://github.com/lavanyakarna/yubi-challenge-portfolio
Live Dashboard: https://meridian-seven-liard.vercel.app/
Target Commit Hash: See final HEAD SHA submitted to coordinator (code commit: 1ddbe043ea63681d59676bee4ccd4fd80a64e587)

## 1. Problem Definition
Meridian autonomously manages **50 distinct client accounts** over **two years (504 trading days = 25,200 account-days)** across 20 multi-asset instruments (`GOVT_BOND`, `CORP_BOND`, `EQUITY`, `GOLD`, `LIQUID`), rebalancing under shocks, friction, and downgrades with **zero compliance breaches or unsuitable trades**.

## 2. Solution Approach with Use Case
- **Ingest:** Stream daily prices and ratings with 4 deterministic stress shocks.
- **Classify:** Label regimes (`RISK_ON`, `HIGH_VOL`, `RATE_HIKE`, `CREDIT_STRESS`, `WARMUP`) from strictly trailing data.
- **Optimize:** Solve target weights across 5 profiles (`ESG_CORE`, `RETIREE`, `BALANCED`, `TREASURY`, `GROWTH_HNI`).
- **Gate:** Enforce 11 deterministic pre-trade rules (`APPROVED`, `CLIPPED`, `REJECTED`).
- **Settle & Audit:** Commit atomically to SQLite WAL with a sequential SHA-256 chain; build an offline HTML dashboard.
- **Trade-Off:** Decoupling the optimizer from an independent gate adds one check per order, eliminating probabilistic rule drift.

## 3. User Interface Design
`report.py` embeds live SQLite data into an offline dashboard (`artifacts/dashboard.html`): animated intro, telemetry ticker, interactive 3D sphere, what-if simulator, 504-day replay with shockwaves and live allocation bar, 50-account table with sparklines and 6 IPS headroom gauges, regime attribution + scatter map, and a Safety Lab (physics gate, 7-rule trade tester, SHA-256 tamper demo, SQL proofs).

## 4. System Architecture & Technical Approach
- **Regime Agent (`agents.py`):** `scikit-learn` Gaussian Mixture Model fit strictly on trailing 20-day volatility, equity momentum, and bond trend (**zero lookahead**).
- **Optimizer (`agents.py`):** `scipy` SLSQP optimizing weights under linear IPS inequalities (equity cap, cash floor, shared issuer/sector caps, duration ceiling, ESG mask, rating floor) via **exact analytical Jacobians**.
- **Ledger (`ledger.py`, `sql/`):** 11 normalized SQLite tables (`WAL`, `foreign_keys=ON`), 8 ANSI-safe queries (no `SQRT`/`POW`), and **6 append-only `BEFORE UPDATE/DELETE` triggers** on `trades`, `cash_ledger`, and `compliance_audit`.
- **Analytics CLI (`analytics.py`):** `ablation` (causal GMM vs static vs 60/40 & 1/N) and `stress` (live unseen crash + downgrade injection).

## 5. Invariants, Concurrency & Edge Conditions
- **Invariants:** `0` IPS breaches (7 SQL rules); NAV recon err `<= ₹0.01`; `0` cash-ledger mismatches; `CHECK(quantity >= 0)` and `CHECK(balance_after_inr >= 0)`; unique `idempotency_key` blocking double fills; unbroken SHA-256 chain.
- **Tests (`tests/`, 27 passing):** Append-only triggers, SHA-256 tamper detection, ESG exclusions, BB downgrade remediation, shared-issuer stacking (`GOVT_OF_INDIA`), **1,500+ adversarial fuzz orders** + 50 shock trials, ablation & custom stress tests, FIFO tax/TLH, SIP/15% redemption, policy A/B, CSV replay & multi-seed determinism.

## 6. Empirical Benchmarks & Performance Metrics
*Env: Win 11 AMD64, Python 3.13.3, 12 CPUs, 18 pinned deps (`requirements.lock`), 8 bps friction, 6.3% rf.*

- **Optimizer Speedup (seeds 42–44, 75,600 acct-days):** Mean runtime `110.151s → 11.316s` (**9.7× faster**, `2,231.9/s`); latency `p50/p95/p99` `11.9/973.7/1092.1ms → 4.8/137.8/228.7ms` (**−79% p99**); seed-42 orders `40,652 → 18,512` (`0` clip/rej, **−54%**); mean client return `+8.71% → +12.45%` (**+3.74pp**).

*Fleet causal ablation & benchmarks (seed 42, 504d):*

| Strategy | Ret% | Sharpe | Sortino | Calmar | MaxDD% | Breaches |
|---|---:|---:|---:|---:|---:|---:|
| **Meridian (GMM)** | **+11.24** | **−0.153** | **−0.203** | **+0.819** | **−6.69** | **0** |
| Regime-Blind | +7.24 | −0.545 | −0.709 | +0.531 | −6.71 | 0 |
| Passive 60/40 | −3.37 | −0.704 | −0.930 | −0.100 | −16.99 | 20,160 |
| Equal-Weight 1/N | +8.04 | −0.396 | −0.519 | +0.541 | −7.30 | N/A |

- **GMM Value-Add:** `+4.00 pp` return, `+0.392` Sharpe, `+0.506` Sortino over static `RISK_ON`; `+14.61 pp` over naive 60/40 (which breaches `40/50` clients).
- **SQL Proofs:** `0/75,600` breaches; `₹0.000000` NAV err; `18,512` valid SHA-256 rows.
- **Unseen Stress (`cli.py stress`):** `−30%` equity crash, `−10%` bond drop, `CB-AAA-REC → BB` on d250 → `10.482s`, `+2.83%` avg ret, **`0` breaches**, `16,989` valid SHA-256 rows.

## 7. Trade-Off Analysis & Scalability Limits
- **Trade-Offs:** Embedded SQLite WAL prioritizes zero-ops reproducibility (<12s) over multi-writer concurrency; `15d` cooldown (21d refresh/shock) cuts churn 54% for tiny tracking drift.
- **10× Scale (500 accounts / 5,000 days):** Single-process SLSQP and SQLite write lock bottleneck first. Remediation: parallelize per-client solves across worker processes and migrate to range-partitioned PostgreSQL with `COPY` batching.

## 8. AI Assistance Audit Log (Mandatory)
- **Tools Used:** Arena.ai Agent Mode (architecture, coding, debugging, dashboard) and Claude.
- **Defects Caught & Fixed:**
 1. *SLSQP Churn & Issuer Bug:* Numerical gradients + separate `GSEC-5Y`/`GSEC-10Y` constraints (sharing `GOVT_OF_INDIA`) caused `110.151s` runtime and `11,916` clipped/rejected orders. Fixed via analytical Jacobians and shared issuer vectors (`9.7×` speedup, `0` clips).
 2. *Incompatible Rewrite:* Rejected an AI-proposed `src/yubi/` module using non-standard SQLite `SQRT()`/`POW()` and Python 3.11 pins.
 3. *CLI & UI Bugs:* Fixed an `if args.html_out:` indent bug in `cli.py` and a tooltip multiplying already-percent `confidence` (`88.0`) by `100`.