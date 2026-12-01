"""Entry point for the Kestrel Trade control desk.

Runs the API and the built UI on loopback. A non-loopback bind is refused rather
than warned about: this process can move money, and the original build exposed it
to every network interface with no authentication (PLAN.md F7).
"""

from __future__ import annotations

import os
import sys

from dotenv import load_dotenv

# Load .env before anything reads the environment, so LIVE_MODE_SECRET set there
# is visible to the first request rather than only after a restart.
load_dotenv()

import uvicorn

from api.app import create_app

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

app = create_app()


def main() -> None:
    host = os.environ.get("KESTREL_HOST", "127.0.0.1").strip()
    port = int(os.environ.get("KESTREL_PORT", "8000"))

    if host not in LOOPBACK_HOSTS:
        print(
            f"Refusing to bind to {host!r}. This service is designed to run on "
            "loopback only; put a reverse proxy in front of it if remote access "
            "is genuinely required.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if not os.environ.get("LIVE_MODE_SECRET", "").strip():
        print(
            "LIVE_MODE_SECRET is not set: live mode cannot be unlocked. "
            "Paper trading is unaffected.",
            file=sys.stderr,
        )

    print(f"Kestrel Trade control desk: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
