#!/usr/bin/env python3
"""Build today's (and the next open) boards and publish them to the `boards` branch.

The Render free tier wipes its disk on every sleep. The app restores boards from
https://raw.githubusercontent.com/NR7600/propscore/boards/ on wake (app/durable.py),
so a wake serves in seconds instead of rebuilding for 5-7 minutes.

Run on a machine with push access (the box):

    .venv/bin/python scripts/publish_boards.py            # build + publish
    .venv/bin/python scripts/publish_boards.py --no-build # publish existing output/*.json
    .venv/bin/python scripts/publish_boards.py --odds     # allow Odds API (default: never)

The `boards` branch holds only derived data, so each publish replaces it with a
single fresh commit (no history growth; boards are ~5 MB each).
Exit code 0 only when every sport's today/open-slate board was published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from propscore.live_status import next_slate_date  # noqa: E402
from propscore.slate_date import build_date_for  # noqa: E402

ET = ZoneInfo("America/New_York")
SPORTS = ("nba", "nhl", "nfl")
OUTPUT = ROOT / "output"
BRANCH = "boards"


def sh(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, check=check)


def build(sport: str, date: str, odds: bool, workers: int) -> bool:
    cmd = [sys.executable, str(ROOT / "run.py"), sport, "--date", date, "--json-only", "--workers", str(workers)]
    env = dict(os.environ)
    if not odds:
        cmd.append("--skip-odds")
        env.pop("ODDS_API_KEY", None)  # never spend credits from the publisher unless --odds
    print(f"[build] {sport} {date}", flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, text=True, capture_output=True)
    if proc.returncode != 0:
        print(f"[build] {sport} {date} FAILED: {(proc.stderr or proc.stdout)[-600:]}", flush=True)
        return False
    return (OUTPUT / f"{sport}_{date}.json").exists()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--odds", action="store_true", help="allow Odds API calls (uses daily budget)")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--repo-dir", default=str(ROOT.parent / "propscore-boards"))
    ap.add_argument("--no-push", action="store_true")
    args = ap.parse_args()

    today = datetime.now(ET).date().isoformat()
    OUTPUT.mkdir(exist_ok=True)

    targets: list[tuple[str, str, bool]] = []  # sport, date, required
    for sport in SPORTS:
        day = build_date_for(sport)
        targets.append((sport, day, True))
        nxt = next_slate_date(sport, day)
        if nxt and nxt > day:
            targets.append((sport, nxt, False))
    print("[plan]", ", ".join(f"{s}:{d}" for s, d, _ in targets), flush=True)

    ok_required = True
    for sport, day, required in targets:
        if args.no_build:
            good = (OUTPUT / f"{sport}_{day}.json").exists()
        else:
            good = build(sport, day, args.odds, args.workers)
        if not good and required:
            ok_required = False

    # Stage a clean orphan checkout of the boards branch.
    repo = Path(args.repo_dir)
    if repo.exists():
        shutil.rmtree(repo)
    remote = sh(["git", "remote", "get-url", "origin"], ROOT).stdout.strip()
    repo.mkdir(parents=True)
    sh(["git", "init", "-q"], repo)
    sh(["git", "checkout", "-q", "--orphan", BRANCH], repo)
    sh(["git", "remote", "add", "origin", remote], repo)
    # Reuse the identity/credential config from the main checkout.
    for key in ("user.name", "user.email"):
        val = sh(["git", "config", key], ROOT, check=False).stdout.strip()
        sh(["git", "config", key, val or ("propscore-bot" if key == "user.name" else "bot@propscore.invalid")], repo)

    entries = []
    for path in sorted(OUTPUT.glob("*_*.json")):
        sport, _, date = path.stem.partition("_")
        if sport not in SPORTS or date < today:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if not data.get("games"):
            continue
        raw = path.read_bytes()
        shutil.copyfile(path, repo / path.name)
        entries.append(
            {
                "sport": sport,
                "date": date,
                "file": path.name,
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "generated_at": data.get("generated_at"),
                "games": len(data.get("games") or []),
            }
        )
    if not entries:
        print("[publish] nothing to publish", flush=True)
        return 1
    manifest = {"published_at": datetime.now(ET).strftime("%Y-%m-%d %I:%M %p ET"), "boards": entries}
    (repo / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "Derived board data for propscore. Replaced wholesale by scripts/publish_boards.py; do not edit.\n",
        encoding="utf-8",
    )
    sh(["git", "add", "-A"], repo)
    sh(["git", "commit", "-q", "-m", f"Boards {today} ({manifest['published_at']})"], repo)
    if args.no_push:
        print("[publish] committed locally (no push)")
    else:
        # The branch only ever holds a single derived-data commit, so it is replaced each time.
        sh(["git", "push", "-q", "--force", "origin", f"{BRANCH}:{BRANCH}"], repo)
        print(f"[publish] pushed {len(entries)} boards: " + ", ".join(f"{e['sport']}_{e['date']}" for e in entries), flush=True)
    return 0 if ok_required else 2


if __name__ == "__main__":
    raise SystemExit(main())
