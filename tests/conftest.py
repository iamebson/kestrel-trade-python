"""Shared test configuration.

Points the audit log at a temporary directory so a test run never leaves a
``trading_bot.log`` in the project root. Resolved lazily by the logger, so
setting it here is early enough.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TEMP_DIR = Path(tempfile.mkdtemp(prefix="kestrel-tests-"))
os.environ.setdefault("KESTREL_LOG_PATH", str(_TEMP_DIR / "trading_bot.log"))