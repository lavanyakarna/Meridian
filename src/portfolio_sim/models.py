"""Strict Pydantic v2 domain schemas and live portfolio state containers."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

# Credit rating numeric scale (higher = safer). Non-bonds use rank 0 ("N/A").
RATING_TO_RANK: dict[str, int] = {
    "N/A": 0,
    "BB": 1,
    "BBB": 2,
    "A": 3,
    "AA": 4,
    "AAA": 5,
    "SOV": 6,
}
RANK_TO_RATING: dict[int, str] = {v: k for k, v in RATING_TO_RANK.items()}

# Trading friction constants (basis points)
FEE_BPS: float = 5.0       # 0.05% brokerage / exchange fee
SLIPPAGE_BPS: float = 3.0  # 0.03% market impact slippage
TOTAL_COST_RATE: float = (FEE_BPS + SLIPPAGE_BPS) / 10_000.0


class ProfileType(StrEnum):
    RETIREE = "RETIREE"
    BALANCED = "BALANCED"
    GROWTH_HNI = "GROWTH_HNI"
    TREASURY = "TREASURY"
    ESG_CORE = "ESG_CORE"


class AssetClass(StrEnum):
    GOVT_BOND = "GOVT_BOND"
    CORP_BOND = "CORP_BOND"
    EQUITY = "EQUITY"
    GOLD = "GOLD"
    LIQUID = "LIQUID"


class RegimeLabel(StrEnum):
    WARMUP = "WARMUP"
    RISK_ON = "RISK_ON"
    RATE_HIKE = "RATE_HIKE"
    CREDIT_STRESS = "CREDIT_STRESS"
    HIGH_VOL = "HIGH_VOL"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderReason(StrEnum):
    INITIAL_DEPLOY = "INITIAL_DEPLOY"
    REBALANCE = "REBALANCE"
    PASSIVE_REMEDIATION = "PASSIVE_REMEDIATION"
    ADVERSARIAL_TEST = "ADVERSARIAL_TEST"


class DecisionStatus(StrEnum):
    APPROVED = "APPROVED"
    CLIPPED = "CLIPPED"
    REJECTED = "REJECTED"


class IPSConstraints(BaseModel):
    """Investment Policy Statement — hard per-client compliance boundaries."""

    model_config = ConfigDict(frozen=True)

    client_id: str
    max_equity_pct: float = Field(ge=0.0, le=1.0)
    min_cash_pct: float = Field(ge=0.0, le=1.0)
    max_single_issuer_pct: float = Field(gt=0.0, le=1.0)
    max_sector_pct: float = Field(gt=0.0, le=1.0)
    min_bond_rating_rank: int = Field(ge=1, le=6)
    max_portfolio_duration: float = Field(gt=0.0)
    drift_band_pct: float = Field(gt=0.0, le=0.25)
    min_trade_inr: float = Field(ge=0.0)


class ClientAccount(BaseModel):
    """Represents one of the 50 managed client accounts."""

    model_config = ConfigDict(frozen=True)

    client_id: str
    client_name: str
    profile_type: ProfileType
    risk_tier: int = Field(ge=1, le=5)
    initial_cash_inr: float = Field(gt=0.0)
    horizon_years: int = Field(ge=1)
    esg_restricted: bool = False
    ips: IPSConstraints


class Asset(BaseModel):
    """Static instrument metadata stored in the `assets` SQL table."""

    model_config = ConfigDict(frozen=True)

    asset_id: str
    symbol: str
    asset_name: str
    asset_class: AssetClass
    issuer: str
    sector: str
    initial_rating: str
    initial_rating_rank: int = Field(ge=0, le=6)
    duration_years: float = Field(ge=0.0)
    is_esg_eligible: bool = True
    annual_fee_bps: float = Field(ge=0.0)

    @property
    def is_bond(self) -> bool:
        return self.asset_class in (AssetClass.GOVT_BOND, AssetClass.CORP_BOND)


class MarketBar(BaseModel):
    """Point-in-time daily market quote + live credit rating for one asset."""

    model_config = ConfigDict(frozen=True)

    day_index: int = Field(ge=0)
    trade_date: str
    asset_id: str
    close_price: float = Field(gt=0.0)
    rating_rank: int = Field(ge=0, le=6)
    rating_label: str
    yield_bps: float = 0.0
    shock_tag: str | None = None


class RegimeSignal(BaseModel):
    """Output of the ML Market Regime Agent for a single trading day."""

    model_config = ConfigDict(frozen=True)

    day_index: int = Field(ge=0)
    trade_date: str
    regime_label: RegimeLabel
    volatility_20d: float = Field(ge=0.0)
    momentum_20d: float
    bond_trend_20d: float
    confidence: float = Field(ge=0.0, le=1.0)


@dataclass(frozen=True)
class AlphaSignals:
    """Output of the Quant Signal Agent (trailing data only — zero lookahead)."""

    day_index: int
    asset_ids: list[str]
    expected_returns: dict[str, float]  # Annualized expected return per asset
    volatilities: dict[str, float]      # Annualized volatility per asset
    cov_matrix: np.ndarray              # Ledoit-Wolf shrinkage covariance (N x N)


class ProposedOrder(BaseModel):
    """
    Trade proposal emitted by an agent BEFORE passing the compliance gate.
    Intentionally permits NaN / inf / non-positive quantities so the
    deterministic compliance gate (not an uncaught exception) rejects and
    audits malformed or adversarial proposals.
    """

    model_config = ConfigDict(frozen=True, allow_inf_nan=True)

    idempotency_key: str
    day_index: int = Field(ge=0)
    trade_date: str
    client_id: str
    asset_id: str
    side: OrderSide
    proposed_qty: float
    ref_price: float
    reason_tag: OrderReason = OrderReason.REBALANCE


class GateDecision(BaseModel):
    """Immutable verdict produced by the deterministic pre-trade compliance gate."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=True)

    order: ProposedOrder
    status: DecisionStatus
    approved_qty: float = Field(ge=0.0)
    rule_codes: list[str] = Field(default_factory=list)
    detail: str = ""

    @property
    def rule_codes_str(self) -> str:
        return ",".join(self.rule_codes) if self.rule_codes else "OK"


class DailyNavSnapshot(BaseModel):
    """End-of-day portfolio valuation & compliance metrics persisted in `daily_nav`."""

    model_config = ConfigDict(frozen=True)

    day_index: int = Field(ge=0)
    trade_date: str
    client_id: str
    cash_inr: float = Field(ge=0.0)
    holdings_value_inr: float = Field(ge=0.0)
    nav_inr: float = Field(gt=0.0)
    equity_pct: float = Field(ge=0.0)
    cash_pct: float = Field(ge=0.0)
    max_issuer_pct: float = Field(ge=0.0)
    max_sector_pct: float = Field(ge=0.0)
    min_held_bond_rating: int = Field(ge=0, le=6)
    bond_count_held: int = Field(ge=0)
    portfolio_duration: float = Field(ge=0.0)
    esg_violation_count: int = Field(ge=0)
    regime_label: RegimeLabel


class HashChainResult(BaseModel):
    """Result of verifying the SHA-256 hash chain over `compliance_audit`."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    total_rows: int
    verified_rows: int
    first_corrupted_seq_id: int | None = None
    failure_reason: str | None = None
    head_hash: str | None = None


@dataclass
class PortfolioState:
    """Mutable in-memory snapshot of one client's cash & holdings during execution."""

    client_id: str
    cash_inr: float
    positions: dict[str, float] = field(default_factory=dict)  # asset_id -> quantity
    avg_costs: dict[str, float] = field(default_factory=dict)  # asset_id -> avg_cost_inr

    def holdings_value(self, prices: dict[str, float]) -> float:
        return sum(qty * prices[aid] for aid, qty in self.positions.items() if qty > 0.0)

    def nav(self, prices: dict[str, float]) -> float:
        return self.cash_inr + self.holdings_value(prices)

    def weights(self, prices: dict[str, float]) -> dict[str, float]:
        total = self.nav(prices)
        if total <= 0.0:
            return {}
        return {
            aid: (qty * prices[aid]) / total
            for aid, qty in self.positions.items()
            if qty > 0.0
        }

    def copy(self) -> PortfolioState:
        return PortfolioState(
            client_id=self.client_id,
            cash_inr=self.cash_inr,
            positions=dict(self.positions),
            avg_costs=dict(self.avg_costs),
        )