"""The execution contract.

Adapters receive an already-sized, already-approved order. They must not
re-check strategy logic or resize: sizing is settled before an order reaches
here, and duplicating that arithmetic is how two code paths drift apart
(PLAN.md F4).
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True, slots=True)
class OrderRequest:
    mode: str
    strategy_id: int
    symbol: str
    side: str
    qty: float
    price: float
    reason: str


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    order_id: int | None
    status: str
    filled_qty: float
    filled_price: float
    fee: float
    pnl: float | None
    message: str
    exchange_order_id: str | None = None

    @property
    def filled(self) -> bool:
        return self.status == "filled"


class ExecutionAdapter(ABC):
    """Turns an approved order into a recorded fill."""

    mode: ClassVar[str]

    @abstractmethod
    def execute(self, conn: sqlite3.Connection, request: OrderRequest) -> ExecutionResult:
        """Apply the order, recording exactly one row in ``orders``."""