"""
Multi-agent decision layer (strictly decoupled from execution and storage).

Agents:
  1. RegimeAgent      — Unsupervised ML (GaussianMixture) market regime classifier
  2. SignalAgent      — Trailing expected return & Ledoit-Wolf shrinkage covariance
  3. AllocationAgent  — Regime-adaptive regularized mean-variance optimizer (SLSQP)
  4. RebalanceAgent   — Drift-band, cooldown, and fee-aware order proposal generator

CRITICAL INVARIANT:
  No agent ever receives prices beyond `day_index` (zero lookahead leakage),
  and no agent writes to the database directly.
"""

from __future__ import annotations

import math
import warnings

import numpy as np
from scipy.optimize import minimize
from sklearn.covariance import LedoitWolf
from sklearn.mixture import GaussianMixture
from sklearn.preprocessing import StandardScaler

from portfolio_sim.models import (
    AlphaSignals,
    Asset,
    AssetClass,
    ClientAccount,
    OrderReason,
    OrderSide,
    PortfolioState,
    ProfileType,
    ProposedOrder,
    RegimeLabel,
    RegimeSignal,
)


class RegimeAgent:
    """
    Detects daily market regimes using expanding trailing features and a
    Gaussian Mixture Model (GMM) refit periodically with zero lookahead leakage.
    """

    def __init__(self, assets: list[Asset], seed: int = 42, refit_every: int = 21) -> None:
        self.seed = seed
        self.refit_every = refit_every
        self.eq_idx = [i for i, a in enumerate(assets) if a.asset_class == AssetClass.EQUITY]
        self.gsec_idx = [i for i, a in enumerate(assets) if a.asset_class == AssetClass.GOVT_BOND]
        self.corp_idx = [i for i, a in enumerate(assets) if a.asset_class == AssetClass.CORP_BOND]

        self._feature_history: list[np.ndarray] = []
        self._scaler: StandardScaler | None = None
        self._gmm: GaussianMixture | None = None
        self._last_fit_day: int = -999
        self._high_vol_cluster: int | None = None

    def _compute_features(self, prices_upto_t: np.ndarray) -> np.ndarray:
        """Compute 4 trailing 20-day features: [eq_vol, eq_mom, gsec_mom, credit_excess]."""
        window = prices_upto_t[-21:]  # 21 prices -> 20 daily log-returns
        log_ret = np.diff(np.log(window), axis=0)

        eq_ret = log_ret[:, self.eq_idx].mean(axis=1)
        gsec_ret = log_ret[:, self.gsec_idx].mean(axis=1)
        corp_ret = log_ret[:, self.corp_idx].mean(axis=1)

        eq_vol_ann = float(np.std(eq_ret, ddof=1) * math.sqrt(252.0))
        eq_mom_20d = float(np.sum(eq_ret))
        gsec_mom_20d = float(np.sum(gsec_ret))
        credit_excess_20d = float(np.sum(corp_ret - gsec_ret))

        return np.array([eq_vol_ann, eq_mom_20d, gsec_mom_20d, credit_excess_20d], dtype=np.float64)

    def predict(self, day_index: int, trade_date: str, prices_upto_t: np.ndarray) -> RegimeSignal:
        """Classify day `day_index` using ONLY `prices_upto_t` (shape: day_index+1, n_assets)."""
        if prices_upto_t.shape[0] < 21:
            return RegimeSignal(
                day_index=day_index,
                trade_date=trade_date,
                regime_label=RegimeLabel.WARMUP,
                volatility_20d=0.12,
                momentum_20d=0.0,
                bond_trend_20d=0.0,
                confidence=0.50,
            )

        feat = self._compute_features(prices_upto_t)
        self._feature_history.append(feat)
        eq_vol, eq_mom, gsec_mom, credit_excess = (float(x) for x in feat)

        gmm_conf = 0.65
        is_gmm_high_vol = False

        # Fit GMM on expanding trailing history once >= 60 observations exist
        n_obs = len(self._feature_history)
        if n_obs >= 60:
            if self._gmm is None or (day_index - self._last_fit_day) >= self.refit_every:
                X = np.vstack(self._feature_history)
                scaler = StandardScaler()
                X_scaled = scaler.fit_transform(X)
                gmm = GaussianMixture(
                    n_components=3,
                    covariance_type="diag",
                    reg_covar=1e-4,
                    max_iter=100,
                    n_init=2,
                    random_state=self.seed,
                )
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    gmm.fit(X_scaled)
                # Anchor the highest-volatility cluster centroid to prevent GMM label switching
                self._high_vol_cluster = int(np.argmax(gmm.means_[:, 0]))
                self._scaler = scaler
                self._gmm = gmm
                self._last_fit_day = day_index

            assert self._scaler is not None and self._gmm is not None
            x_cur = self._scaler.transform(feat.reshape(1, -1))
            probs = self._gmm.predict_proba(x_cur)[0]
            pred_cluster = int(np.argmax(probs))
            gmm_conf = float(np.clip(probs[pred_cluster], 0.34, 0.999))
            is_gmm_high_vol = pred_cluster == self._high_vol_cluster

        # Semantic regime labeling combining GMM posterior + trailing macro anchors
        if eq_vol >= 0.24 or eq_mom <= -0.075 or (is_gmm_high_vol and eq_vol >= 0.20):
            label = RegimeLabel.HIGH_VOL
        elif gsec_mom <= -0.025:
            label = RegimeLabel.RATE_HIKE
        elif credit_excess <= -0.018 or (is_gmm_high_vol and credit_excess <= -0.008):
            label = RegimeLabel.CREDIT_STRESS
        else:
            label = RegimeLabel.RISK_ON

        return RegimeSignal(
            day_index=day_index,
            trade_date=trade_date,
            regime_label=label,
            volatility_20d=round(eq_vol, 5),
            momentum_20d=round(eq_mom, 5),
            bond_trend_20d=round(gsec_mom, 5),
            confidence=round(gmm_conf, 4),
        )


class SignalAgent:
    """
    Produces expected annual returns and a Ledoit-Wolf shrinkage covariance matrix
    using strictly trailing rolling price windows.
    """

    def __init__(self, assets: list[Asset], lookback_days: int = 60) -> None:
        self.assets = assets
        self.asset_ids = [a.asset_id for a in assets]
        self.lookback_days = lookback_days
        self._prior_returns = np.array([self._base_prior(a) for a in assets], dtype=np.float64)
        self._prior_vols = np.array([self._base_vol(a) for a in assets], dtype=np.float64)

    @staticmethod
    def _base_prior(asset: Asset) -> float:
        if asset.asset_class == AssetClass.GOVT_BOND:
            return 0.070 + 0.001 * asset.duration_years
        if asset.asset_class == AssetClass.CORP_BOND:
            spread = {5: 0.007, 4: 0.014, 3: 0.024, 2: 0.036, 1: 0.010}.get(
                asset.initial_rating_rank, 0.012
            )
            return 0.071 + spread
        if asset.asset_class == AssetClass.LIQUID:
            return 0.063
        if asset.asset_class == AssetClass.GOLD:
            return 0.088
        return 0.125  # EQUITY

    @staticmethod
    def _base_vol(asset: Asset) -> float:
        if asset.asset_class == AssetClass.GOVT_BOND:
            return 0.018 + 0.006 * asset.duration_years
        if asset.asset_class == AssetClass.CORP_BOND:
            return 0.025 + 0.006 * asset.duration_years
        if asset.asset_class == AssetClass.LIQUID:
            return 0.004
        if asset.asset_class == AssetClass.GOLD:
            return 0.12
        return 0.18  # EQUITY

    def estimate(self, day_index: int, prices_upto_t: np.ndarray) -> AlphaSignals:
        """Compute expected returns and Ledoit-Wolf covariance from trailing window."""
        n_rows, n_assets = prices_upto_t.shape
        if n_rows < 16:
            cov = np.diag(self._prior_vols ** 2)
            return AlphaSignals(
                day_index=day_index,
                asset_ids=self.asset_ids,
                expected_returns={aid: float(self._prior_returns[i]) for i, aid in enumerate(self.asset_ids)},
                volatilities={aid: float(self._prior_vols[i]) for i, aid in enumerate(self.asset_ids)},
                cov_matrix=cov,
            )

        window = prices_upto_t[-(self.lookback_days + 1) :]
        log_ret = np.diff(np.log(window), axis=0)

        # Blend trailing empirical return (shrunk heavily to curb noise) with domain prior
        emp_ann = np.mean(log_ret, axis=0) * 252.0
        shrink_w = min(0.30, log_ret.shape[0] / 200.0)
        mu = (1.0 - shrink_w) * self._prior_returns + shrink_w * np.clip(emp_ann, -0.20, 0.30)

        # Ledoit-Wolf shrinkage covariance matrix (guaranteed positive semi-definite)
        col_stds = np.std(log_ret, axis=0)
        if np.all(col_stds > 1e-10) and log_ret.shape[0] >= 20:
            lw = LedoitWolf(assume_centered=False)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                lw.fit(log_ret)
            cov = lw.covariance_ * 252.0
        else:
            cov = np.cov(log_ret, rowvar=False) * 252.0
            cov = np.atleast_2d(cov)

        # Ridge regularization ensures strict positive definiteness for SLSQP
        cov = 0.5 * (cov + cov.T) + np.eye(n_assets) * 1e-6
        vols = np.sqrt(np.maximum(np.diag(cov), 1e-8))

        return AlphaSignals(
            day_index=day_index,
            asset_ids=self.asset_ids,
            expected_returns={aid: float(mu[i]) for i, aid in enumerate(self.asset_ids)},
            volatilities={aid: float(vols[i]) for i, aid in enumerate(self.asset_ids)},
            cov_matrix=cov,
        )


class AllocationAgent:
    """
    Solves a regime-adaptive, L2-regularized mean-variance optimization problem
    per client account using SLSQP with exact analytical Jacobians.
    """

    def __init__(self, assets: list[Asset]) -> None:
        self.assets = assets
        self.asset_ids = [a.asset_id for a in assets]

        # Pre-index shared issuers & sectors (only needed when >= 2 assets share one)
        issuer_groups: dict[str, list[int]] = {}
        sector_groups: dict[str, list[int]] = {}
        for i, a in enumerate(assets):
            issuer_groups.setdefault(a.issuer, []).append(i)
            sector_groups.setdefault(a.sector, []).append(i)

        self._shared_issuer_vecs: list[np.ndarray] = []
        for idxs in issuer_groups.values():
            if len(idxs) >= 2:
                v = np.zeros(len(assets), dtype=np.float64)
                v[idxs] = 1.0
                self._shared_issuer_vecs.append(v)

        self._shared_sector_vecs: list[np.ndarray] = []
        for idxs in sector_groups.values():
            if len(idxs) >= 2:
                v = np.zeros(len(assets), dtype=np.float64)
                v[idxs] = 1.0
                self._shared_sector_vecs.append(v)

        self._ones = np.ones(len(assets), dtype=np.float64)

    def target_weights(
        self,
        client: ClientAccount,
        signals: AlphaSignals,
        regime: RegimeSignal,
        live_ratings: dict[str, int],
    ) -> dict[str, float]:
        """Return target portfolio weight map (asset_id -> weight in [0, 1])."""
        ips = client.ips
        n = len(self.assets)

        # Regime adjustments (defensive shifts during adverse market moods)
        if regime.regime_label == RegimeLabel.HIGH_VOL:
            eq_scale, extra_cash, dur_penalty, credit_penalty = 0.65, 0.04, 0.002, 0.015
        elif regime.regime_label == RegimeLabel.CREDIT_STRESS:
            eq_scale, extra_cash, dur_penalty, credit_penalty = 0.78, 0.025, 0.002, 0.022
        elif regime.regime_label == RegimeLabel.RATE_HIKE:
            eq_scale, extra_cash, dur_penalty, credit_penalty = 0.88, 0.025, 0.010, 0.005
        else:  # RISK_ON or WARMUP
            eq_scale, extra_cash, dur_penalty, credit_penalty = 0.96, 0.012, 0.000, 0.000

        target_cash = min(0.45, ips.min_cash_pct + extra_cash)
        investable = max(0.0, 1.0 - target_cash)
        target_eq_cap = ips.max_equity_pct * eq_scale

        # Risk aversion lambda mapped from client risk tier (1=safest -> 5=most aggressive)
        risk_aversion = {1: 12.0, 2: 8.0, 3: 5.0, 4: 3.0, 5: 2.0}[client.risk_tier]
        l2_reg = 0.12  # Smooth diversification across eligible issuers

        mu = np.array([signals.expected_returns[aid] for aid in self.asset_ids], dtype=np.float64)
        bounds: list[tuple[float, float]] = []
        eq_mask = np.zeros(n, dtype=np.float64)
        dur_vec = np.zeros(n, dtype=np.float64)

        issuer_cap = ips.max_single_issuer_pct * 0.975
        sector_cap = ips.max_sector_pct * 0.975
        dur_cap = ips.max_portfolio_duration * 0.970

        for i, a in enumerate(self.assets):
            rating = live_ratings[a.asset_id]

            if client.esg_restricted and not a.is_esg_eligible:
                bounds.append((0.0, 0.0))
                continue
            if a.asset_class == AssetClass.EQUITY and ips.max_equity_pct <= 0.0:
                bounds.append((0.0, 0.0))
                continue
            if a.is_bond and rating < ips.min_bond_rating_rank:
                bounds.append((0.0, 0.0))
                continue

            if a.is_bond:
                mu[i] -= dur_penalty * a.duration_years
                if a.asset_class == AssetClass.CORP_BOND:
                    mu[i] -= credit_penalty * max(0, 6 - rating) * 0.5
            elif a.asset_class == AssetClass.GOLD:
                if regime.regime_label in (RegimeLabel.HIGH_VOL, RegimeLabel.CREDIT_STRESS):
                    mu[i] += 0.025
                if client.profile_type == ProfileType.TREASURY:
                    bounds.append((0.0, 0.03))
                    continue

            upper = min(issuer_cap, investable)
            if a.asset_class == AssetClass.EQUITY:
                eq_mask[i] = 1.0
                upper = min(upper, target_eq_cap)
            if a.is_bond or a.asset_class == AssetClass.LIQUID:
                dur_vec[i] = a.duration_years

            bounds.append((0.0, max(0.0, upper)))

        eligible = [i for i, (_, hi) in enumerate(bounds) if hi > 0.0]
        if not eligible or investable <= 1e-6:
            return {}

        cov = signals.cov_matrix

        def objective(w: np.ndarray) -> float:
            return 0.5 * risk_aversion * float(w @ cov @ w) - float(mu @ w) + 0.5 * l2_reg * float(w @ w)

        def grad(w: np.ndarray) -> np.ndarray:
            return risk_aversion * (cov @ w) - mu + l2_reg * w

        # Exact linear analytical Jacobians eliminate 20x finite-difference evaluations
        ones = self._ones
        neg_ones = -ones
        constraints: list[dict[str, object]] = [
            {"type": "ineq", "fun": lambda w: investable - float(ones @ w), "jac": lambda w: neg_ones},
        ]
        if target_eq_cap > 0.0 and float(np.sum(eq_mask)) > 0.0:
            neg_eq = -eq_mask
            constraints.append(
                {"type": "ineq", "fun": lambda w: target_eq_cap - float(eq_mask @ w), "jac": lambda w: neg_eq}
            )
        if float(np.sum(dur_vec)) > 0.0:
            neg_dur = -dur_vec
            constraints.append(
                {"type": "ineq", "fun": lambda w: dur_cap - float(dur_vec @ w), "jac": lambda w: neg_dur}
            )
        for v in self._shared_issuer_vecs:
            neg_v = -v
            constraints.append(
                {"type": "ineq", "fun": lambda w, vec=v: issuer_cap - float(vec @ w), "jac": lambda w, nv=neg_v: nv}
            )
        for v in self._shared_sector_vecs:
            neg_v = -v
            constraints.append(
                {"type": "ineq", "fun": lambda w, vec=v: sector_cap - float(vec @ w), "jac": lambda w, nv=neg_v: nv}
            )

        # Strictly feasible interior starting point
        w0 = np.zeros(n, dtype=np.float64)
        for i in eligible:
            w0[i] = min(0.03, bounds[i][1])

        res = minimize(
            objective,
            w0,
            jac=grad,
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"maxiter": 35, "ftol": 1e-5},
        )

        w_opt = res.x if (res.success and np.all(np.isfinite(res.x))) else w0
        w_opt = np.clip(w_opt, 0.0, 1.0)
        total_w = float(np.sum(w_opt))
        if total_w > investable and total_w > 0.0:
            w_opt *= investable / total_w

        return {
            self.asset_ids[i]: float(w_opt[i])
            for i in range(n)
            if w_opt[i] > 0.008  # Skip tiny <0.8% dust positions
        }


class RebalanceAgent:
    """
    Converts target weights into concrete SELL-then-BUY order proposals using
    drift-band triggers, rebalance cooldown, and minimum trade thresholds.
    """

    def __init__(self, cooldown_days: int = 15) -> None:
        self.cooldown_days = cooldown_days
        self._last_rebalance_day: dict[str, int] = {}

    def propose_orders(
        self,
        day_index: int,
        trade_date: str,
        client: ClientAccount,
        state: PortfolioState,
        target_weights: dict[str, float],
        prices: dict[str, float],
        regime_changed: bool = False,
    ) -> list[ProposedOrder]:
        """Return ordered list of ProposedOrder (SELLs before BUYs)."""
        nav = state.nav(prices)
        if nav <= 0.0:
            return []

        is_initial = day_index == 0 and sum(state.positions.values()) == 0.0
        reason = OrderReason.INITIAL_DEPLOY if is_initial else OrderReason.REBALANCE

        curr_weights = state.weights(prices)
        all_assets = sorted(set(curr_weights.keys()) | set(target_weights.keys()))

        if not is_initial:
            last_day = self._last_rebalance_day.get(client.client_id, -999)
            min_gap = 5 if regime_changed else self.cooldown_days
            if (day_index - last_day) < min_gap:
                return []

            max_drift = max(
                (abs(curr_weights.get(aid, 0.0) - target_weights.get(aid, 0.0)) for aid in all_assets),
                default=0.0,
            )
            if max_drift < client.ips.drift_band_pct and not regime_changed:
                return []

        sells: list[ProposedOrder] = []
        buys: list[ProposedOrder] = []

        for aid in all_assets:
            price = prices[aid]
            if price <= 0.0:
                continue
            curr_val = state.positions.get(aid, 0.0) * price
            tgt_w = target_weights.get(aid, 0.0)
            tgt_val = tgt_w * nav
            delta_val = tgt_val - curr_val

            is_full_exit = tgt_w == 0.0 and curr_val > 1.0
            if not is_full_exit and abs(delta_val) < client.ips.min_trade_inr:
                continue

            if delta_val < 0.0:
                qty = state.positions.get(aid, 0.0) if is_full_exit else min(
                    state.positions.get(aid, 0.0), abs(delta_val) / price
                )
                if qty > 1e-6:
                    sells.append(
                        ProposedOrder(
                            idempotency_key=f"d{day_index:04d}:{client.client_id}:{reason.value}:SELL:{aid}",
                            day_index=day_index,
                            trade_date=trade_date,
                            client_id=client.client_id,
                            asset_id=aid,
                            side=OrderSide.SELL,
                            proposed_qty=round(qty, 6),
                            ref_price=price,
                            reason_tag=reason,
                        )
                    )
            else:
                qty = delta_val / price
                if qty > 1e-6:
                    buys.append(
                        ProposedOrder(
                            idempotency_key=f"d{day_index:04d}:{client.client_id}:{reason.value}:BUY:{aid}",
                            day_index=day_index,
                            trade_date=trade_date,
                            client_id=client.client_id,
                            asset_id=aid,
                            side=OrderSide.BUY,
                            proposed_qty=round(qty, 6),
                            ref_price=price,
                            reason_tag=reason,
                        )
                    )

        orders = sells + buys
        if orders:
            self._last_rebalance_day[client.client_id] = day_index
        return orders