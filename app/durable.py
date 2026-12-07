"""Durable board storage for hosts with a wiped disk (Render free tier).

Finished board JSONs are published to the public `boards` branch of the
GitHub repo (see scripts/publish_boards.py). On startup, and again before any
on-demand rebuild, the app restores today's and upcoming boards from there
instead of rebuilding them from ESPN, so a wake serves in seconds.

Read-only for the app: no token or secret is needed on the server.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests

from app.board_store import OUTPUT_DIR, today_et

log = logging.getLogger("propscore.durable")

BASE_URL = os.environ.get(
    "PROPSCORE_BOARDS_URL",
    "https://raw.githubusercontent.com/NR7600/propscore/boards",
).rstrip("/")
ENABLED = os.environ.get("PROPSCORE_RESTORE", "1").strip().lower() not in {"0", "false", "no", "off"}
SPORTS = ("nba", "nhl", "nfl")
MANIFEST_TTL = 60.0

_lock = threading.Lock()
_manifest_cache: tuple[float, dict[str, Any] | None] = (0.0, None)


def _get(path: str, timeout: float) -> requests.Response:
    # Query string defeats the raw.githubusercontent CDN's ~5 minute cache.
    return requests.get(
        f"{BASE_URL}/{path}",
        params={"t": int(time.time())},
        timeout=timeout,
        headers={"User-Agent": "propscore-restore", "Cache-Control": "no-cache"},
    )


def fetch_manifest(timeout: float = 10.0, force: bool = False) -> dict[str, Any] | None:
    global _manifest_cache
    now = time.time()
    with _lock:
        if not force and _manifest_cache[1] is not None and _manifest_cache[0] > now:
            return _manifest_cache[1]
    try:
        resp = _get("manifest.json", timeout)
        if resp.status_code != 200:
            log.warning("Board manifest HTTP %s", resp.status_code)
            return None
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("Board manifest unavailable: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    with _lock:
        _manifest_cache = (now + MANIFEST_TTL, data)
    return data


def _download(entry: dict[str, Any], timeout: float) -> bool:
    sport, date, name = entry["sport"], entry["date"], entry["file"]
    dest = OUTPUT_DIR / f"{sport}_{date}.json"
    try:
        resp = _get(name, timeout)
        if resp.status_code != 200:
            log.warning("Restore %s HTTP %s", name, resp.status_code)
            return False
        raw = resp.content
        want = entry.get("sha256")
        if want and hashlib.sha256(raw).hexdigest() != want:
            log.warning("Restore %s failed checksum", name)
            return False
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not data.get("games"):
            log.warning("Restore %s has no games; ignoring", name)
            return False
    except (requests.RequestException, ValueError, UnicodeDecodeError) as exc:
        log.warning("Restore %s failed: %s", name, exc)
        return False
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, dest)
    log.info("Restored %s %s from durable storage (%d KB)", sport, date, len(raw) // 1024)
    return True


def restore_boards(sport: str | None = None, date: str | None = None, budget: float = 40.0) -> list[str]:
    """Restore missing boards dated today or later. Returns restored file stems.

    Never overwrites a board already on disk. `sport`/`date` narrow the scope.
    """
    if not ENABLED:
        return []
    deadline = time.time() + budget
    manifest = fetch_manifest(timeout=min(10.0, budget))
    if not manifest:
        return []
    today = today_et()
    restored: list[str] = []
    for entry in manifest.get("boards") or []:
        try:
            esport, edate = entry["sport"], entry["date"]
            entry["file"]
        except (KeyError, TypeError):
            continue
        if esport not in SPORTS or edate < today:
            continue
        if (sport and esport != sport) or (date and edate != date):
            continue
        if (OUTPUT_DIR / f"{esport}_{edate}.json").exists():
            continue
        remaining = deadline - time.time()
        if remaining <= 1:
            log.warning("Restore budget exhausted")
            break
        if _download(entry, timeout=min(20.0, remaining)):
            restored.append(f"{esport}_{edate}")
    if restored:
        try:
            from app.response_cache import clear as clear_response_cache
            clear_response_cache()
        except Exception:
            pass
    return restored
