"""Deterministic risk boundary.

`RiskGateway` is the stateful pre-trade authority: it owns the kill switch, the
order reservations, the high-water mark and the clock, and it issues signed,
single-use approvals. `evaluate_risk` is the older pure, advisory evaluation
that never approves.
"""

from .approval import ApprovalError, ApprovalSigner, ApprovalToken, ApprovalVerifier, intent_digest
from .clock import Clock, ManualClock, SystemClock
from .evaluator import (
    PriceReference,
    RiskEvaluation,
    RiskEvaluationError,
    RiskLimits,
    RiskRuntimeState,
    evaluate_risk,
)
from .gateway import GatewayDecision, GatewayPolicy, Reservation, RiskGateway, RiskGatewayError
from .trading_runtime_gate import (
    BLOCKED_RUNTIME_CAPABILITIES,
    REQUIRED_RUNTIME_EVIDENCE,
    RuntimeActivationDecision,
    RuntimeMode,
    TradingRuntimeActivationReport,
    TradingRuntimeActivationRequest,
    TradingRuntimeGateError,
    evaluate_trading_runtime_activation,
)

__all__ = [
    "ApprovalError",
    "ApprovalSigner",
    "ApprovalToken",
    "ApprovalVerifier",
    "Clock",
    "GatewayDecision",
    "GatewayPolicy",
    "ManualClock",
    "Reservation",
    "RiskGateway",
    "RiskGatewayError",
    "SystemClock",
    "intent_digest",
    "BLOCKED_RUNTIME_CAPABILITIES",
    "PriceReference",
    "REQUIRED_RUNTIME_EVIDENCE",
    "RiskEvaluation",
    "RiskEvaluationError",
    "RiskLimits",
    "RiskRuntimeState",
    "RuntimeActivationDecision",
    "RuntimeMode",
    "TradingRuntimeActivationReport",
    "TradingRuntimeActivationRequest",
    "TradingRuntimeGateError",
    "evaluate_risk",
    "evaluate_trading_runtime_activation",
]
