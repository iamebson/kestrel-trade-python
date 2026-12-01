"""Build a distributable zip of the control desk.

The receiver needs no Node and no terminal: they unzip it, double-click
"Start Kestrel Trade.bat", and the browser opens.

Run from anywhere:

    python tools/build_release.py

Produces ``build/release/kestrel-trade-<date>.zip``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = ROOT / "build" / "release"

#: Files copied as-is to the root of the package.
INCLUDE_FILES = (
    "main.py",
    "requirements.txt",
    ".env.example",
    "README.md",
    "Start Kestrel Trade.bat",
)

#: Directories copied wholesale (Python bytecode excluded).
INCLUDE_DIRS = ("api", "service")

#: Anything matching these must never ship.
FORBIDDEN = ("bot.db", ".env", "trading_bot.log", "__pycache__", ".pyc")

START_HERE = """Kestrel Trade - how to start
=============================

1. Double-click "Start Kestrel Trade.bat".

2. Wait a minute the first time. It sets itself up, then a browser window
   opens showing the control desk.

3. Leave the black window open while the bot runs. Closing it stops the bot.

That is all. Every later run is the same double-click and starts in seconds.

You need Python 3.13 or newer installed already. If it is missing, the launcher
tells you where to get it.

This copy trades on paper money only. It cannot place real orders.

More detail is in README.md.
"""


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def build_ui() -> Path:
    """Run the frontend build and return the dist directory."""
    npm = "npm.cmd" if os.name == "nt" else "npm"
    print("building the user interface ...")
    completed = subprocess.run(
        [npm, "run", "build"],
        cwd=ROOT,
        check=False,
    )
    if completed.returncode != 0:
        _fail("the UI build failed; fix that before packaging.")

    dist = ROOT / "dist"
    if not (dist / "index.html").exists():
        _fail("the UI build produced no dist/index.html.")
    return dist


def stage(dist: Path, stamp: str) -> Path:
    """Copy everything the receiver needs into a clean staging directory."""
    staging = OUTPUT_DIR / f"kestrel-trade-{stamp}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)

    for name in INCLUDE_FILES:
        source = ROOT / name
        if not source.exists():
            _fail(f"missing required file: {name}")
        shutil.copy2(source, staging / name)

    for name in INCLUDE_DIRS:
        shutil.copytree(
            ROOT / name,
            staging / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

    shutil.copytree(dist, staging / "dist")
    (staging / "START HERE.txt").write_text(START_HERE, encoding="utf-8")

    _assert_clean(staging)
    return staging


def _assert_clean(staging: Path) -> None:
    """Refuse to ship secrets, databases or bytecode."""
    problems: list[str] = []
    for path in staging.rglob("*"):
        relative = path.relative_to(staging).as_posix()
        for forbidden in FORBIDDEN:
            if relative == forbidden or relative.endswith(forbidden):
                problems.append(relative)
    if problems:
        _fail(f"refusing to package these files: {', '.join(sorted(set(problems)))}")


def archive(staging: Path, stamp: str) -> Path:
    target = OUTPUT_DIR / f"kestrel-trade-{stamp}.zip"
    target.unlink(missing_ok=True)

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(staging).as_posix())

    return target


def main() -> None:
    stamp = date.today().isoformat()
    dist = build_ui()
    staging = stage(dist, stamp)
    target = archive(staging, stamp)

    size_mb = target.stat().st_size / (1024 * 1024)
    with zipfile.ZipFile(target) as bundle:
        count = len(bundle.namelist())

    print()
    print(f"package: {target}")
    print(f"files:   {count}")
    print(f"size:    {size_mb:.1f} MB")
    print()
    print("Send that zip to the operator. They unzip it and double-click")
    print('"Start Kestrel Trade.bat".')


if __name__ == "__main__":
    main()