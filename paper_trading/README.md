# Paper Trading

Local-only paper trading harness.

Current state:

- deterministic simulated fills;
- local paper account state;
- portfolio snapshots from paper fills;
- OMS lifecycle audit events;
- no exchange client;
- no broker client;
- no network;
- no credentials;
- no live trading;
- no autonomous trading loop.

The simulator only accepts an `OrderIntent` together with an `APPROVE`
`RiskCheckResult` and an `ApprovalToken` signed by the `RiskGateway` for exactly
that intent. The token is verified and spent on use: an approval for another
order, an expired approval, a reused approval or a hand-built `APPROVE` result
without a token is refused.

Paper fills do not imply live approval. Any future live execution still requires
separate gates, credentials policy, deterministic risk approval, kill-switch
controls and audit/reconciliation.
