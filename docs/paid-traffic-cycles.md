# Core monthly traffic reset

Select **Monthly (Core)** in the existing plan reset-strategy editor.
Only finite, non-trial subscriptions with a traffic limit can use it.
Core sends NO_RESET to the panel and keeps its own fixed 30-day UTC grid.
The five native Remnawave strategies retain their existing behavior.

The paid term and the traffic period are separate. Early renewal extends the
paid expiry, preserves the counter and keeps the original reset boundary.
A new paid term after expiry starts a fresh grid. The task runs once a minute
and resets only an eligible live profile at a due boundary.

A persistent claim precedes the non-idempotent reset request. Only the worker
that created it may send the request. Retried jobs observe the panel's reset
marker instead of issuing another reset. The same profile lock coordinates
purchases, refunds, and other shop-side profile changes. Ambiguous operations
are held for reconciliation; elapsed time alone is not proof of failure.

Changing a plan does not automatically transfer existing subscriptions to
Core or back to native resets. Existing native subscriptions keep their
original strategy. Legacy imports and migration of their historical counters
are outside this feature. Direct panel edits and other deployments are not
covered by shop-side locks.

## Operator reconciliation

Use the application CLI:

    python -m app.cli.traffic_cycles review-list
    python -m app.cli.traffic_cycles review-inspect --help
    python -m app.cli.traffic_cycles review-resolve --help
    python -m app.cli.traffic_cycles renewal-list
    python -m app.cli.traffic_cycles renewal-inspect --help
    python -m app.cli.traffic_cycles renewal-resolve --help

Only resolve a claim using current evidence. Stop unrelated profile writers
and independently verify that no old request can still execute before
authorizing a retry or releasing a renewal claim. An unchanged marker by
itself is not proof. Mutations require the maintenance confirmation and a
reason; preserve the audit records. A late verified payment after a failed or
canceled order can establish a fresh claim, not reuse a released one.

The migration refuses downgrade while Core plans, managed cycles, reset
journals or recovery audit records exist. Never delete them to force rollback.
