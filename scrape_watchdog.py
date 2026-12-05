#!/usr/bin/env python3
"""Run a command and restart it whenever data/scraper.log stops changing.

The gazette site sometimes leaves a connection half-open; requests' timeout
only covers gaps between bytes, so the scraper can hang forever. The scraper
resumes from data/state.json, so killing and restarting it loses nothing.

    py scrape_watchdog.py [--stall 600] [--max-restarts 100] -- <command...>
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def say(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] watchdog: {msg}"
    print(line, flush=True)
    with (ROOT / "data" / "watchdog.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--log", default=str(ROOT / "data" / "scraper.log"))
    p.add_argument("--stall", type=int, default=900, help="seconds without log activity before restart")
    p.add_argument("--max-restarts", type=int, default=100)
    p.add_argument("command", nargs=argparse.REMAINDER)
    args = p.parse_args()
    cmd = [c for c in args.command if c != "--"]
    if not cmd:
        p.error("no command given")

    # Any of these changing means progress: the log (metadata pages), the CSV
    # (rewritten every 25 PDFs) and the resume state.
    watched = [Path(args.log), ROOT / "data" / "gazette_index.csv", ROOT / "data" / "state.json"]
    restarts = 0
    while True:
        say(f"start (restart {restarts}): {' '.join(cmd)}")
        proc = subprocess.Popen(cmd, cwd=ROOT)
        started = time.time()
        while proc.poll() is None:
            time.sleep(15)
            last = max([started] + [f.stat().st_mtime for f in watched if f.exists()])
            if time.time() - last > args.stall:
                say(f"no log activity for {args.stall}s; killing pid {proc.pid}")
                kill_tree(proc)
                break
        else:
            say(f"exited with code {proc.returncode}")
            if proc.returncode == 0:
                return 0
        restarts += 1
        if restarts > args.max_restarts:
            say("too many restarts; giving up")
            return 1
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
