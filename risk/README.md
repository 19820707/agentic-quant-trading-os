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
- instrument rules from the `InstrumentRegistry`: the symbol must be registered
  on the venue, tradable and not expired; quantity on the lot grid and within
  bounds; limit price on the tick grid; order value above the venue minimum;
- duplicate order intent;
- stale or future-dated price reference, and reference mismatch;
- max order notional, price band, minimum liquidity;
- short selling of spot assets (policy-controlled), and cash sufficiency: the
  full price of a spot purchase or the initial margin of a derivative order;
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
- only linear instruments (notional = quantity x price x multiplier); inverse
  contracts are not modelled;
- margin is checked per order against free cash in the quote asset. There is no
  portfolio margin, maintenance-margin or liquidation model, and no funding;
- the paper account and the backtest settle every fill in full, so they accept
  spot instruments only. Derivatives are sized and risk-checked, not simulated;
- the daily baseline and high-water mark are held in memory and are distorted
  by deposits or withdrawals;
- approvals are symmetric (shared key). An execution engine that should only
  verify needs an asymmetric signature, which requires a reviewed dependency.

Runtime activation:

- `trading_runtime_gate` evaluates requests to move toward backtest, paper, controlled-live or production modes;
- the gate is executable and auditable, but remains fail-closed;
- broker SDKs, exchange SDKs, credentials, network access, order submission, order cancellation and live trading are always denied in the current phase;
- every future execution path must still require deterministic risk review, `ApprovedOrder`, execution-engine isolation and audit evidence.
