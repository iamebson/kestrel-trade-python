"""Application factory.

Security posture, per PLAN.md F7:

* The server is meant to be bound to loopback only. ``main.py`` refuses anything
  else, because the original build listened on every interface with no
  authentication at all.
* State-changing requests are refused when they come from another origin, which
  stops a random web page in the operator's browser from driving the bot.
* Error responses never include exception text or stack traces.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.routes import router
from service.bot.core import db
from service.bot.data.market_feed import get_candles
from service.bot.engine import TradingEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: Origins permitted to make state-changing requests.
ALLOWED_ORIGIN_HOSTS = {"127.0.0.1", "localhost", "::1"}

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_log = logging.getLogger("kestrel.api")


def create_app(
    *,
    db_path: str | Path | None = None,
    engine: TradingEngine | None = None,
    feed: Any = None,
    ui_dist: str | Path | None = None,
) -> FastAPI:
    path = Path(db_path) if db_path is not None else db.default_db_path()

    # Migrate and seed once at startup; requests then open their own connections.
    bootstrap = db.open_database(path)
    bootstrap.close()

    app = FastAPI(
        title="Kestrel Trade",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.db_path = str(path)
    app.state.engine = engine or TradingEngine()
    app.state.feed = feed or get_candles

    _install_origin_guard(app)
    _install_error_handlers(app)
    app.include_router(router)
    _install_ui(app, ui_dist)
    return app


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------


def _install_origin_guard(app: FastAPI) -> None:
    @app.middleware("http")
    async def refuse_foreign_origins(request: Request, call_next):
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin:
                host = urlparse(origin).hostname
                if host not in ALLOWED_ORIGIN_HOSTS:
                    _log.warning("Refused cross-origin %s from %r", request.method, origin)
                    return JSONResponse(
                        {"error": "Cross-origin requests are not allowed."},
                        status_code=403,
                    )
        return await call_next(request)


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Registered against Starlette's class, not FastAPI's subclass: the
        # router raises the parent type for unmatched routes, so a handler on
        # the subclass would miss plain 404s.
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ())[1:]) or "request"
        message = str(first.get("msg", "Invalid request."))
        return JSONResponse(
            {"error": f"{location}: {message}"}, status_code=400
        )

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Log the detail, return nothing revealing.
        _log.exception("Unhandled API error: %s", exc)
        return JSONResponse(
            {"error": "Internal error. See the server log."}, status_code=500
        )


# --------------------------------------------------------------------------
# Static UI
# --------------------------------------------------------------------------


def _install_ui(app: FastAPI, ui_dist: str | Path | None) -> None:
    dist = Path(ui_dist) if ui_dist is not None else PROJECT_ROOT / "dist"
    index = dist / "index.html"

    if not index.exists():

        @app.get("/")
        def api_only() -> JSONResponse:
            return JSONResponse(
                {
                    "service": "Kestrel Trade API",
                    "ui": "not built",
                    "hint": "Run the frontend build to serve the control desk here.",
                }
            )

        return

    assets = dist / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    resolved_dist = dist.resolve()

    @app.get("/{full_path:path}")
    async def spa(full_path: str) -> FileResponse:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found.")

        if full_path:
            candidate = (dist / full_path).resolve()
            if candidate.is_file() and candidate.is_relative_to(resolved_dist):
                return FileResponse(candidate)

        return FileResponse(index)