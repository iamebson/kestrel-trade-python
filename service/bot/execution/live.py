"""Live trading adapter.

Deliberately not implemented. The original build recorded a fake ``'open'``
order with a synthetic identifier and reported it as filled, which made the UI
show live trades that never happened (PLAN.md F6). Raising is the honest
behaviour: nothing here can quietly imply a real order exists.

Live trading is a separate milestone that needs exchange request signing,
balance synchronisation from the exchange rather than this local ledger, fill
reconciliation, and an idempotency key per submission.
"""

from __future__ import annotations

import sqlite3

from service.bot.execution.base import ExecutionAdapter, ExecutionResult, OrderRequest


class LiveExecutionAdapter(ExecutionAdapter):
    """Placeholder that refuses to trade."""

    mode = "live"

    def execute(
        self, conn: sqlite3.Connection, request: OrderRequest
    ) -> ExecutionResult:  # pragma: no cover - raising is the behaviour
        raise NotImplementedError(
            "Live trading is not implemented. No order was placed and nothing "
            "was recorded. Until the live milestone lands, use paper mode."
        )