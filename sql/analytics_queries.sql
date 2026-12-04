-- =============================================================================
-- SentinelPortfolio Analytical SQL Suite (Executed directly by ledger.py)
-- Each query begins with a `-- name: <key>` marker so Python loads it cleanly.
-- Uses pure standard SQLite (CTEs + Window Functions) with zero optional
-- math-extension dependencies for 100% Windows/macOS/Linux Docker portability.
-- =============================================================================

-- name: zero_breach_proof
-- Scans ALL 25,200 end-of-day account snapshots against each client's IPS.
-- INVARIANT: Must return 0 rows! (0.0001 = 1 basis point rounding epsilon)
SELECT
    dn.day_index,
    dn.trade_date,
    dn.client_id,
    c.profile_type,
    CASE
        WHEN dn.equity_pct > ips.max_equity_pct + 0.0001 THEN 'MAX_EQUITY_EXCEEDED'
        WHEN dn.cash_pct + 0.0001 < ips.min_cash_pct THEN 'MIN_CASH_BREACHED'
        WHEN dn.max_issuer_pct > ips.max_single_issuer_pct + 0.0001 THEN 'MAX_ISSUER_EXCEEDED'
        WHEN dn.max_sector_pct > ips.max_sector_pct + 0.0001 THEN 'MAX_SECTOR_EXCEEDED'
        WHEN dn.bond_count_held > 0 AND dn.min_held_bond_rating < ips.min_bond_rating_rank THEN 'BOND_RATING_BREACH'
        WHEN dn.portfolio_duration > ips.max_portfolio_duration + 0.001 THEN 'MAX_DURATION_EXCEEDED'
        WHEN dn.esg_violation_count > 0 THEN 'ESG_EXCLUSION_BREACH'
    END AS breach_type,
    ROUND(dn.equity_pct, 5) AS equity_pct,
    ips.max_equity_pct,
    ROUND(dn.cash_pct, 5) AS cash_pct,
    ips.min_cash_pct,
    ROUND(dn.max_issuer_pct, 5) AS max_issuer_pct,
    ips.max_single_issuer_pct,
    ROUND(dn.max_sector_pct, 5) AS max_sector_pct,
    ips.max_sector_pct,
    dn.min_held_bond_rating,
    ips.min_bond_rating_rank,
    ROUND(dn.portfolio_duration, 4) AS portfolio_duration,
    ips.max_portfolio_duration,
    dn.esg_violation_count
FROM daily_nav dn
JOIN ips_constraints ips ON ips.client_id = dn.client_id
JOIN clients c ON c.client_id = dn.client_id
WHERE dn.equity_pct > ips.max_equity_pct + 0.0001
   OR dn.cash_pct + 0.0001 < ips.min_cash_pct
   OR dn.max_issuer_pct > ips.max_single_issuer_pct + 0.0001
   OR dn.max_sector_pct > ips.max_sector_pct + 0.0001
   OR (dn.bond_count_held > 0 AND dn.min_held_bond_rating < ips.min_bond_rating_rank)
   OR dn.portfolio_duration > ips.max_portfolio_duration + 0.001
   OR dn.esg_violation_count > 0
ORDER BY dn.day_index, dn.client_id;

-- name: accounting_reconciliation
-- Verifies cash + holdings_value == nav_inr within INR 0.01 across ALL days.
-- INVARIANT: mismatched_rows must equal 0!
SELECT
    COUNT(*) AS total_snapshots,
    SUM(
        CASE WHEN ABS((cash_inr + holdings_value_inr) - nav_inr) > 0.01 THEN 1 ELSE 0 END
    ) AS mismatched_rows,
    ROUND(MAX(ABS((cash_inr + holdings_value_inr) - nav_inr)), 6) AS max_abs_error_inr
FROM daily_nav;

-- name: cash_ledger_reconciliation
-- Double-entry proof: SUM(all cash_ledger deltas) == latest running balance == final EOD cash.
-- INVARIANT: Must return 0 rows!
WITH ledger_sum AS (
    SELECT
        client_id,
        SUM(delta_inr) AS sum_deltas_inr
    FROM cash_ledger
    GROUP BY client_id
),
latest_ledger AS (
    SELECT
        client_id,
        balance_after_inr,
        ROW_NUMBER() OVER (PARTITION BY client_id ORDER BY entry_id DESC) AS rn
    FROM cash_ledger
),
latest_nav AS (
    SELECT
        client_id,
        cash_inr AS final_nav_cash_inr,
        ROW_NUMBER() OVER (PARTITION BY client_id ORDER BY day_index DESC) AS rn
    FROM daily_nav
)
SELECT
    ls.client_id,
    ROUND(ls.sum_deltas_inr, 4) AS sum_deltas_inr,
    ROUND(ll.balance_after_inr, 4) AS ledger_balance_inr,
    ROUND(ln.final_nav_cash_inr, 4) AS nav_cash_inr,
    ROUND(ABS(ls.sum_deltas_inr - ll.balance_after_inr), 6) AS ledger_diff_inr,
    ROUND(ABS(ll.balance_after_inr - ln.final_nav_cash_inr), 6) AS nav_diff_inr
FROM ledger_sum ls
JOIN latest_ledger ll ON ll.client_id = ls.client_id AND ll.rn = 1
JOIN latest_nav ln ON ln.client_id = ls.client_id AND ln.rn = 1
WHERE ABS(ls.sum_deltas_inr - ll.balance_after_inr) > 0.01
   OR ABS(ll.balance_after_inr - ln.final_nav_cash_inr) > 0.01
ORDER BY ls.client_id;

-- name: rolling_max_drawdown
-- Computes worst peak-to-trough percentage drop per client using unbounded running MAX.
WITH peaks AS (
    SELECT
        client_id,
        day_index,
        trade_date,
        nav_inr,
        MAX(nav_inr) OVER (
            PARTITION BY client_id
            ORDER BY day_index
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS running_peak_inr
    FROM daily_nav
),
drawdowns AS (
    SELECT
        client_id,
        day_index,
        trade_date,
        (nav_inr - running_peak_inr) / NULLIF(running_peak_inr, 0.0) AS drawdown_frac
    FROM peaks
)
SELECT
    d.client_id,
    c.profile_type,
    ROUND(100.0 * MIN(d.drawdown_frac), 2) AS max_drawdown_pct
FROM drawdowns d
JOIN clients c ON c.client_id = d.client_id
GROUP BY d.client_id, c.profile_type
ORDER BY max_drawdown_pct ASC;

-- name: client_performance_summary
-- Full leaderboard per client: returns, daily variance, fees, slippage, trade counts,
-- compliance gate saves, and within-profile RANK().
WITH daily_returns AS (
    SELECT
        client_id,
        day_index,
        nav_inr,
        (nav_inr - LAG(nav_inr) OVER (PARTITION BY client_id ORDER BY day_index))
            / NULLIF(LAG(nav_inr) OVER (PARTITION BY client_id ORDER BY day_index), 0.0) AS daily_ret
    FROM daily_nav
),
ret_stats AS (
    SELECT
        client_id,
        COUNT(daily_ret) AS return_days,
        AVG(daily_ret) AS mean_daily_ret,
        MAX(0.0, AVG(daily_ret * daily_ret) - AVG(daily_ret) * AVG(daily_ret)) AS var_daily_ret
    FROM daily_returns
    WHERE daily_ret IS NOT NULL
    GROUP BY client_id
),
final_nav AS (
    SELECT
        client_id,
        nav_inr AS ending_nav_inr,
        ROW_NUMBER() OVER (PARTITION BY client_id ORDER BY day_index DESC) AS rn
    FROM daily_nav
),
trade_agg AS (
    SELECT
        client_id,
        COUNT(*) AS trade_count,
        SUM(gross_amount_inr) AS total_traded_inr,
        SUM(fee_inr) AS total_fees_inr,
        SUM(slippage_inr) AS total_slippage_inr
    FROM trades
    GROUP BY client_id
),
audit_agg AS (
    SELECT
        client_id,
        SUM(CASE WHEN decision = 'CLIPPED' THEN 1 ELSE 0 END) AS clipped_orders,
        SUM(CASE WHEN decision = 'REJECTED' THEN 1 ELSE 0 END) AS rejected_orders
    FROM compliance_audit
    GROUP BY client_id
),
drawdown_peaks AS (
    SELECT
        client_id,
        nav_inr,
        MAX(nav_inr) OVER (
            PARTITION BY client_id
            ORDER BY day_index
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS peak_inr
    FROM daily_nav
),
dd_agg AS (
    SELECT
        client_id,
        MIN((nav_inr - peak_inr) / NULLIF(peak_inr, 0.0)) AS max_dd_frac
    FROM drawdown_peaks
    GROUP BY client_id
)
SELECT
    RANK() OVER (
        PARTITION BY c.profile_type
        ORDER BY ((fn.ending_nav_inr - c.initial_cash_inr) / c.initial_cash_inr) DESC
    ) AS profile_rank,
    c.client_id,
    c.profile_type,
    c.risk_tier,
    ROUND(c.initial_cash_inr, 2) AS initial_cash_inr,
    ROUND(fn.ending_nav_inr, 2) AS ending_nav_inr,
    ROUND(100.0 * (fn.ending_nav_inr - c.initial_cash_inr) / c.initial_cash_inr, 2) AS total_return_pct,
    ROUND(100.0 * dd.max_dd_frac, 2) AS max_drawdown_pct,
    rs.mean_daily_ret,
    rs.var_daily_ret,
    COALESCE(ta.trade_count, 0) AS trade_count,
    ROUND(COALESCE(ta.total_traded_inr, 0.0) / c.initial_cash_inr, 2) AS turnover_ratio,
    ROUND(COALESCE(ta.total_fees_inr, 0.0), 2) AS total_fees_inr,
    ROUND(COALESCE(ta.total_slippage_inr, 0.0), 2) AS total_slippage_inr,
    COALESCE(aa.clipped_orders, 0) AS clipped_orders,
    COALESCE(aa.rejected_orders, 0) AS rejected_orders
FROM clients c
JOIN final_nav fn ON fn.client_id = c.client_id AND fn.rn = 1
JOIN ret_stats rs ON rs.client_id = c.client_id
JOIN dd_agg dd ON dd.client_id = c.client_id
LEFT JOIN trade_agg ta ON ta.client_id = c.client_id
LEFT JOIN audit_agg aa ON aa.client_id = c.client_id
ORDER BY c.profile_type, profile_rank;

-- name: compliance_gate_breakdown
-- Shows how many proposed orders were APPROVED, CLIPPED, or REJECTED per rule code.
SELECT
    decision,
    rule_codes,
    COUNT(*) AS order_count,
    ROUND(100.0 * COUNT(*) / NULLIF(SUM(COUNT(*)) OVER (), 0), 2) AS pct_of_total,
    ROUND(
        AVG(
            CASE
                WHEN decision = 'CLIPPED' AND proposed_qty > 0
                THEN 100.0 * (proposed_qty - approved_qty) / proposed_qty
                ELSE 0.0
            END
        ),
        2
    ) AS avg_clip_reduction_pct
FROM compliance_audit
GROUP BY decision, rule_codes
ORDER BY
    CASE decision
        WHEN 'REJECTED' THEN 1
        WHEN 'CLIPPED' THEN 2
        ELSE 3
    END,
    order_count DESC;

-- name: regime_performance_attribution
-- Evaluates average portfolio behavior and returns grouped by ML-detected regime.
WITH daily_returns AS (
    SELECT
        client_id,
        day_index,
        regime_label,
        equity_pct,
        cash_pct,
        (nav_inr - LAG(nav_inr) OVER (PARTITION BY client_id ORDER BY day_index))
            / NULLIF(LAG(nav_inr) OVER (PARTITION BY client_id ORDER BY day_index), 0.0) AS daily_ret
    FROM daily_nav
),
regime_blocks AS (
    SELECT
        mr.regime_label,
        SUM(CASE WHEN ca.decision IN ('CLIPPED', 'REJECTED') THEN 1 ELSE 0 END) AS gated_orders
    FROM compliance_audit ca
    JOIN market_regimes mr ON mr.day_index = ca.day_index
    GROUP BY mr.regime_label
)
SELECT
    dr.regime_label,
    COUNT(DISTINCT dr.day_index) AS trading_days,
    ROUND(10000.0 * AVG(dr.daily_ret), 2) AS avg_daily_ret_bps,
    MAX(0.0, AVG(dr.daily_ret * dr.daily_ret) - AVG(dr.daily_ret) * AVG(dr.daily_ret)) AS var_daily_ret,
    ROUND(100.0 * AVG(dr.equity_pct), 2) AS avg_equity_pct,
    ROUND(100.0 * AVG(dr.cash_pct), 2) AS avg_cash_pct,
    COALESCE(rb.gated_orders, 0) AS gated_orders
FROM daily_returns dr
LEFT JOIN regime_blocks rb ON rb.regime_label = dr.regime_label
WHERE dr.daily_ret IS NOT NULL
GROUP BY dr.regime_label
ORDER BY trading_days DESC;

-- name: profile_risk_summary
-- Executive summary across the 5 investor profiles (10 accounts each).
WITH final_nav AS (
    SELECT
        client_id,
        nav_inr AS ending_nav_inr,
        ROW_NUMBER() OVER (PARTITION BY client_id ORDER BY day_index DESC) AS rn
    FROM daily_nav
),
peaks AS (
    SELECT
        client_id,
        nav_inr,
        MAX(nav_inr) OVER (
            PARTITION BY client_id
            ORDER BY day_index
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        ) AS peak_inr
    FROM daily_nav
),
client_dd AS (
    SELECT
        client_id,
        MIN((nav_inr - peak_inr) / NULLIF(peak_inr, 0.0)) AS max_dd_frac
    FROM peaks
    GROUP BY client_id
),
alloc_avg AS (
    SELECT
        client_id,
        AVG(equity_pct) AS avg_eq,
        AVG(cash_pct) AS avg_cash,
        AVG(portfolio_duration) AS avg_dur
    FROM daily_nav
    GROUP BY client_id
)
SELECT
    c.profile_type,
    COUNT(*) AS accounts,
    ROUND(AVG(c.initial_cash_inr), 0) AS avg_start_inr,
    ROUND(AVG(fn.ending_nav_inr), 0) AS avg_end_inr,
    ROUND(AVG(100.0 * (fn.ending_nav_inr - c.initial_cash_inr) / c.initial_cash_inr), 2) AS avg_return_pct,
    ROUND(100.0 * MIN(cd.max_dd_frac), 2) AS worst_max_dd_pct,
    ROUND(100.0 * AVG(aa.avg_eq), 2) AS avg_equity_pct,
    ROUND(100.0 * AVG(aa.avg_cash), 2) AS avg_cash_pct,
    ROUND(AVG(aa.avg_dur), 2) AS avg_duration_yrs
FROM clients c
JOIN final_nav fn ON fn.client_id = c.client_id AND fn.rn = 1
JOIN client_dd cd ON cd.client_id = c.client_id
JOIN alloc_avg aa ON aa.client_id = c.client_id
GROUP BY c.profile_type
ORDER BY avg_return_pct DESC;