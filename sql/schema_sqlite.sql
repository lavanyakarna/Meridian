-- =============================================================================
-- Autonomous Portfolio Management System — SQLite Production Schema (WAL Mode)
-- Enforces at the database layer:
--   1. Referential integrity (FOREIGN KEY)
--   2. Non-negative cash balances & asset quantities (CHECK constraints)
--   3. Idempotent order processing (UNIQUE idempotency_key)
--   4. Append-only immutability on trades, cash_ledger, compliance_audit
--   5. Cryptographic SHA-256 hash chain fields on compliance_audit
-- =============================================================================

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA temp_store = MEMORY;
PRAGMA cache_size = -32000;

-- 1. Client Master (50 heterogeneous accounts across 5 investor profiles)
CREATE TABLE IF NOT EXISTS clients (
    client_id           TEXT PRIMARY KEY,
    client_name         TEXT NOT NULL,
    profile_type        TEXT NOT NULL CHECK (
                            profile_type IN ('RETIREE', 'BALANCED', 'GROWTH_HNI', 'TREASURY', 'ESG_CORE')
                        ),
    risk_tier           INTEGER NOT NULL CHECK (risk_tier BETWEEN 1 AND 5),
    initial_cash_inr    REAL NOT NULL CHECK (initial_cash_inr > 0.0),
    horizon_years       INTEGER NOT NULL CHECK (horizon_years >= 1),
    esg_restricted      INTEGER NOT NULL DEFAULT 0 CHECK (esg_restricted IN (0, 1))
);

-- 2. Investment Policy Statement (IPS) — hard per-client safety rules
-- Bond rating_rank scale: SOV=6, AAA=5, AA=4, A=3, BBB=2, BB=1 (0 = non-bond)
CREATE TABLE IF NOT EXISTS ips_constraints (
    client_id               TEXT PRIMARY KEY REFERENCES clients(client_id),
    max_equity_pct          REAL NOT NULL CHECK (max_equity_pct >= 0.0 AND max_equity_pct <= 1.0),
    min_cash_pct            REAL NOT NULL CHECK (min_cash_pct >= 0.0 AND min_cash_pct <= 1.0),
    max_single_issuer_pct   REAL NOT NULL CHECK (max_single_issuer_pct > 0.0 AND max_single_issuer_pct <= 1.0),
    max_sector_pct          REAL NOT NULL CHECK (max_sector_pct > 0.0 AND max_sector_pct <= 1.0),
    min_bond_rating_rank    INTEGER NOT NULL CHECK (min_bond_rating_rank BETWEEN 1 AND 6),
    max_portfolio_duration  REAL NOT NULL CHECK (max_portfolio_duration > 0.0),
    drift_band_pct          REAL NOT NULL CHECK (drift_band_pct > 0.0 AND drift_band_pct <= 0.25),
    min_trade_inr           REAL NOT NULL CHECK (min_trade_inr >= 0.0)
);

-- 3. Investable Asset Universe (~20 instruments across 5 asset classes)
CREATE TABLE IF NOT EXISTS assets (
    asset_id                TEXT PRIMARY KEY,
    symbol                  TEXT NOT NULL UNIQUE,
    asset_name              TEXT NOT NULL,
    asset_class             TEXT NOT NULL CHECK (
                                asset_class IN ('GOVT_BOND', 'CORP_BOND', 'EQUITY', 'GOLD', 'LIQUID')
                            ),
    issuer                  TEXT NOT NULL,
    sector                  TEXT NOT NULL,
    initial_rating          TEXT NOT NULL,
    initial_rating_rank     INTEGER NOT NULL CHECK (initial_rating_rank BETWEEN 0 AND 6),
    duration_years          REAL NOT NULL CHECK (duration_years >= 0.0),
    is_esg_eligible         INTEGER NOT NULL CHECK (is_esg_eligible IN (0, 1)),
    annual_fee_bps          REAL NOT NULL CHECK (annual_fee_bps >= 0.0)
);

-- 4. Daily Market Prices & Live Credit Ratings (504 days x 20 assets = 10,080 rows)
CREATE TABLE IF NOT EXISTS market_prices (
    day_index       INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date      TEXT NOT NULL,
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id),
    close_price     REAL NOT NULL CHECK (close_price > 0.0),
    rating_rank     INTEGER NOT NULL CHECK (rating_rank BETWEEN 0 AND 6),
    rating_label    TEXT NOT NULL,
    yield_bps       REAL NOT NULL DEFAULT 0.0,
    shock_tag       TEXT,
    PRIMARY KEY (day_index, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_market_prices_date ON market_prices (trade_date, asset_id);

-- 5. Daily ML-Detected Market Regimes (504 rows, no lookahead leakage)
CREATE TABLE IF NOT EXISTS market_regimes (
    day_index       INTEGER PRIMARY KEY CHECK (day_index >= 0),
    trade_date      TEXT NOT NULL UNIQUE,
    regime_label    TEXT NOT NULL CHECK (
                        regime_label IN ('WARMUP', 'RISK_ON', 'RATE_HIKE', 'CREDIT_STRESS', 'HIGH_VOL')
                    ),
    volatility_20d  REAL NOT NULL CHECK (volatility_20d >= 0.0),
    momentum_20d    REAL NOT NULL,
    bond_trend_20d  REAL NOT NULL,
    confidence      REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0)
);

-- 6. Proposed Orders (APPROVED, CLIPPED, or REJECTED — idempotent via UNIQUE key)
CREATE TABLE IF NOT EXISTS orders (
    order_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    day_index       INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date      TEXT NOT NULL,
    client_id       TEXT NOT NULL REFERENCES clients(client_id),
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id),
    side            TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    proposed_qty    REAL NOT NULL,
    approved_qty    REAL NOT NULL CHECK (approved_qty >= 0.0),
    ref_price       REAL NOT NULL,
    reason_tag      TEXT NOT NULL CHECK (
                        reason_tag IN ('INITIAL_DEPLOY', 'REBALANCE', 'PASSIVE_REMEDIATION', 'ADVERSARIAL_TEST')
                    ),
    status          TEXT NOT NULL CHECK (status IN ('APPROVED', 'CLIPPED', 'REJECTED')),
    rule_codes      TEXT NOT NULL DEFAULT 'OK',
    created_at_utc  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_client_day ON orders (client_id, day_index);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status, rule_codes);

-- 7. Executed Trades (APPEND-ONLY)
CREATE TABLE IF NOT EXISTS trades (
    trade_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            INTEGER NOT NULL UNIQUE REFERENCES orders(order_id),
    day_index           INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date          TEXT NOT NULL,
    client_id           TEXT NOT NULL REFERENCES clients(client_id),
    asset_id            TEXT NOT NULL REFERENCES assets(asset_id),
    side                TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity            REAL NOT NULL CHECK (quantity > 0.0),
    exec_price          REAL NOT NULL CHECK (exec_price > 0.0),
    gross_amount_inr    REAL NOT NULL CHECK (gross_amount_inr > 0.0),
    fee_inr             REAL NOT NULL CHECK (fee_inr >= 0.0),
    slippage_inr        REAL NOT NULL CHECK (slippage_inr >= 0.0),
    net_cash_delta_inr  REAL NOT NULL,
    executed_at_utc     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trades_client_day ON trades (client_id, day_index);

-- 8. Live Client Positions (non-negative quantity = zero accidental shorting)
CREATE TABLE IF NOT EXISTS positions (
    client_id       TEXT NOT NULL REFERENCES clients(client_id),
    asset_id        TEXT NOT NULL REFERENCES assets(asset_id),
    quantity        REAL NOT NULL CHECK (quantity >= 0.0),
    avg_cost_inr    REAL NOT NULL CHECK (avg_cost_inr >= 0.0),
    updated_day     INTEGER NOT NULL CHECK (updated_day >= 0),
    PRIMARY KEY (client_id, asset_id)
);

-- 9. Double-Entry Cash Ledger (APPEND-ONLY, non-negative balance_after_inr)
CREATE TABLE IF NOT EXISTS cash_ledger (
    entry_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id           TEXT NOT NULL REFERENCES clients(client_id),
    day_index           INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date          TEXT NOT NULL,
    entry_type          TEXT NOT NULL CHECK (
                            entry_type IN ('INITIAL_DEPOSIT', 'BUY_SETTLEMENT', 'SELL_SETTLEMENT')
                        ),
    delta_inr           REAL NOT NULL,
    balance_after_inr   REAL NOT NULL CHECK (balance_after_inr >= 0.0),
    ref_trade_id        INTEGER REFERENCES trades(trade_id),
    note                TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cash_ledger_client ON cash_ledger (client_id, entry_id);

-- 10. Compliance Audit Log (APPEND-ONLY + SHA-256 Hash Chain)
CREATE TABLE IF NOT EXISTS compliance_audit (
    seq_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    day_index       INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date      TEXT NOT NULL,
    client_id       TEXT NOT NULL REFERENCES clients(client_id),
    order_id        INTEGER REFERENCES orders(order_id),
    asset_id        TEXT NOT NULL,
    side            TEXT NOT NULL,
    decision        TEXT NOT NULL CHECK (decision IN ('APPROVED', 'CLIPPED', 'REJECTED')),
    rule_codes      TEXT NOT NULL,
    proposed_qty    REAL NOT NULL,
    approved_qty    REAL NOT NULL CHECK (approved_qty >= 0.0),
    detail          TEXT NOT NULL,
    prev_hash       TEXT NOT NULL CHECK (length(prev_hash) = 64),
    record_hash     TEXT NOT NULL UNIQUE CHECK (length(record_hash) = 64),
    recorded_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_decision ON compliance_audit (decision, rule_codes);
CREATE INDEX IF NOT EXISTS idx_audit_client_day ON compliance_audit (client_id, day_index);

-- 11. Daily End-of-Day NAV & Compliance Snapshots (50 clients x 504 days = 25,200 rows)
CREATE TABLE IF NOT EXISTS daily_nav (
    day_index               INTEGER NOT NULL CHECK (day_index >= 0),
    trade_date              TEXT NOT NULL,
    client_id               TEXT NOT NULL REFERENCES clients(client_id),
    cash_inr                REAL NOT NULL CHECK (cash_inr >= 0.0),
    holdings_value_inr      REAL NOT NULL CHECK (holdings_value_inr >= 0.0),
    nav_inr                 REAL NOT NULL CHECK (nav_inr > 0.0),
    equity_pct              REAL NOT NULL CHECK (equity_pct >= 0.0 AND equity_pct <= 1.0001),
    cash_pct                REAL NOT NULL CHECK (cash_pct >= 0.0 AND cash_pct <= 1.0001),
    max_issuer_pct          REAL NOT NULL CHECK (max_issuer_pct >= 0.0 AND max_issuer_pct <= 1.0001),
    max_sector_pct          REAL NOT NULL CHECK (max_sector_pct >= 0.0 AND max_sector_pct <= 1.0001),
    min_held_bond_rating    INTEGER NOT NULL CHECK (min_held_bond_rating BETWEEN 0 AND 6),
    bond_count_held         INTEGER NOT NULL DEFAULT 0 CHECK (bond_count_held >= 0),
    portfolio_duration      REAL NOT NULL CHECK (portfolio_duration >= 0.0),
    esg_violation_count     INTEGER NOT NULL DEFAULT 0 CHECK (esg_violation_count >= 0),
    regime_label            TEXT NOT NULL,
    PRIMARY KEY (day_index, client_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_nav_client ON daily_nav (client_id, day_index);
CREATE INDEX IF NOT EXISTS idx_daily_nav_regime ON daily_nav (regime_label);

-- =============================================================================
-- Database-Enforced Append-Only Triggers (Immutability Invariants)
-- =============================================================================
CREATE TRIGGER IF NOT EXISTS trg_trades_no_update
BEFORE UPDATE ON trades
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: trades is append-only (UPDATE forbidden)');
END;

CREATE TRIGGER IF NOT EXISTS trg_trades_no_delete
BEFORE DELETE ON trades
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: trades is append-only (DELETE forbidden)');
END;

CREATE TRIGGER IF NOT EXISTS trg_cash_ledger_no_update
BEFORE UPDATE ON cash_ledger
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: cash_ledger is append-only (UPDATE forbidden)');
END;

CREATE TRIGGER IF NOT EXISTS trg_cash_ledger_no_delete
BEFORE DELETE ON cash_ledger
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: cash_ledger is append-only (DELETE forbidden)');
END;

CREATE TRIGGER IF NOT EXISTS trg_compliance_audit_no_update
BEFORE UPDATE ON compliance_audit
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: compliance_audit is append-only (UPDATE forbidden)');
END;

CREATE TRIGGER IF NOT EXISTS trg_compliance_audit_no_delete
BEFORE DELETE ON compliance_audit
BEGIN
    SELECT RAISE(ABORT, 'INVARIANT VIOLATION: compliance_audit is append-only (DELETE forbidden)');
END;