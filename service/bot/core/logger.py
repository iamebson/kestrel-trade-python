"""Audit logging: a row in ``system_logs`` plus a rotating file.

Two destinations on purpose. The table is what the UI reads and what survives
as long as the database does; the file is what an operator can read while the
app is not running, and is size-capped so a long-running bot cannot fill the
disk (PLAN.md F24).

File logging is best-effort: a failure to write the file must never take down a
trading cycle, so exceptions are swallowed after the database row is written.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from logging.handlers import RotatingFileHandler
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[3]

#: 5 MB per file, three rotations kept.
MAX_LOG_BYTES = 5_000_000
BACKUP_COUNT = 3

_VALID_LEVELS = ("INFO", "WARN", "ERROR")

# One cached logger per resolved path, so tests can redirect the file and
# production keeps a single open handle.
_loggers: dict[Path, logging.Logger] = {}


def log_path() -> Path:
    """Where the text log lives. Override with ``KESTREL_LOG_PATH``."""
    override = os.environ.get("KESTREL_LOG_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return _PROJECT_ROOT / "trading_bot.log"


def _file_logger() -> logging.Logger:
    path = log_path()
    logger = _loggers.get(path)
    if logger is not None:
        return logger

    logger = logging.getLogger(f"kestrel.trade.{path}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=MAX_LOG_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        logger.addHandler(handler)
    _loggers[path] = logger
    return logger


def log_event(
    conn: sqlite3.Connection,
    level: str,
    source: str,
    message: str,
) -> None:
    """Record an event in the database and the text log.

    ``level`` must be one of INFO/WARN/ERROR; anything else is stored as INFO
    rather than raising, because a logging call must never be the thing that
    breaks a cycle.
    """
    normalised = level.upper()
    if normalised not in _VALID_LEVELS:
        normalised = "INFO"

    conn.execute(
        "INSERT INTO system_logs (level, source, message) VALUES (?, ?, ?)",
        (normalised, source, message),
    )

    try:
        _file_logger().log(
            getattr(logging, normalised, logging.INFO), "(%s) %s", source, message
        )
    except OSError:
        # Disk full, permissions, a sync client holding the file: the database
        # row already exists, so the audit trail is intact.
        pass