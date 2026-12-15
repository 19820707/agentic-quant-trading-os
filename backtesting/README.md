# Backtesting

Deterministic local event-driven research backtesting.

Current state:

- local OHLCV event loop;
- strategy signal generation;
- optional `OrderIntent` creation for research only;
- with `allow_paper_fills`, every order goes through `RiskGateway` and a signed
  approval, evaluated against the simulated portfolio as it stands;
- without it, risk is evaluated as advice only and nothing fills;
- orders fill at the next bar's open for the instrument, never at the close of
  the bar that produced the signal;
- equity is cash plus positions marked at the latest close;
- configurable fees and slippage (`fee_bps`, `slippage_bps`); a run with both at
  zero carries a `zero_cost_model` warning;
- bars must be chronological and unique per instrument;
- no external datasets;
- no network;
- no credentials;
- no live trading;
- no production approval.

Backtest results are evidence, not approval. A backtest cannot approve paper
trading, live trading, production deployment, broker credentials, exchange
access or execution. Any future execution path must still pass through the
deterministic risk gateway and separate approval gates.


Known limits of the fill model: one price per bar (the open), full immediate
fills, no spread, no latency, no volume participation cap and no resting
orders. Market orders only, with a fixed quantity per signal.
