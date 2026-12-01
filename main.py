"""Entry point for the Kestrel Trade control desk.

Runs the API and the built UI on loopback. A non-loopback bind is refused rather
than warned about: this process can move money, and the original build exposed it
to every network interface with no authentication (PLAN.md F7).

Normally started by double-clicking "Start Kestrel Trade.bat", which prepares the
Python environment first. Running ``python main.py`` directly works too.
"""

from __future__ import annotations

import os
import sys
import threading
import webbrowser

from dotenv import load_dotenv

# Load .env before anything reads the environment, so LIVE_MODE_SECRET set there
# is visible to the first request rather than only after a restart.
load_dotenv()

import uvicorn

from api.app import create_app

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

_BROWSER_DISABLED = {"1", "true", "yes", "on"}

app = create_app()


def _open_browser(url: str, delay: float = 1.5) -> None:
    """Open the control desk once the server has had a moment to bind.

    Runs on a daemon thread because ``uvicorn.run`` blocks. Set
    ``KESTREL_NO_BROWSER=1`` to skip this (useful for tests and for anyone
    running the service under a supervisor).
    """
    if os.environ.get("KESTREL_NO_BROWSER", "").strip().lower() in _BROWSER_DISABLED:
        return
    try:
        timer = threading.Timer(delay, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    except Exception:  # noqa: BLE001 - never stop the bot because a browser failed
        print(f"Open {url} in a browser to use the control desk.", file=sys.stderr)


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

    # "::1" needs brackets in a URL; the loopback aliases do not.
    browser_host = "127.0.0.1" if host == "::1" else host
    url = f"http://{browser_host}:{port}"

    print(f"Kestrel Trade control desk: {url}")
    _open_browser(url)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()