# Risk

Boundary for deterministic risk controls.

Current state:

- `RiskGateway` (`gateway.py`): the stateful pre-trade authority for paper and
  backtest runs. It owns the kill switch, the reservations for approved orders,
  the order-rate window, the high-water mark, the day's starting equity and the
  clock. It approves or rejects, and an approval carries a signed token.
- `ApprovalToken` (`approval.py`): HMAC-SHA256 signed, bound to one order
  intent by a digest of its fields, expiring, and accepted once.
- `evaluate_risk` (`evaluator.py`): the older pure evaluation. It trusts the
  state the caller passes in and never approves; clean checks return `REVIEW`.
  It remains for advisory use.
- no live approvals, no venue access, no production runtime.

Gateway checks:

- kill switch (engaged at start; any caller may engage, release needs two
  distinct approvers);
- duplicate order intent;
- stale or future-dated price reference, and reference mismatch;
- max order notional, price band, minimum liquidity;
- short selling and cash sufficiency (both policy-controlled);
- projected symbol, venue (gross) and total gross exposure, including orders
  already approved and not yet finished;
- projected leverage against equity (cash plus market value of positions);
- open order count and order rate, from the gateway's own records;
- daily loss, absolute drawdown and drawdown as a fraction of the high-water mark.

An order that only reduces an existing position skips the exposure and loss
limits, so a breached limit never traps the portfolio in the losing position.
The kill switch still blocks it.

Known limits:

- no `RESIZE` decision: an order over a limit is rejected, not shrunk;
- instruments are treated as spot (notional = quantity x price): no contract
  multiplier, lot size, tick size or margin model;
- the daily baseline and high-water mark are held in memory and are distorted
  by deposits or withdrawals;
- approvals are symmetric (shared key). An execution engine that should only
  verify needs an asymmetric signature, which requires a reviewed dependency.

Runtime activation:

- `trading_runtime_gate` evaluates requests to move toward backtest, paper, controlled-live or production modes;
- the gate is executable and auditable, but remains fail-closed;
- broker SDKs, exchange SDKs, credentials, network access, order submission, order cancellation and live trading are always denied in the current phase;
- every future execution path must still require deterministic risk review, `ApprovedOrder`, execution-engine isolation and audit evidence.
