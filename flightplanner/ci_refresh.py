"""GitHub Actions side of the "Update with latest weather" button.

    python -m flightplanner.ci_refresh --site _site --data _data [--report FOLDER]

_site is a checkout of gh-pages, _data a checkout of the private `data` branch. Rebuilds the report(s) with the latest
weather from the saved inputs, adds the result as a new version (the previous one is kept as v-<time>.html) and
regenerates the site index. The workflow commits and pushes _site afterwards.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--report", default="")
    ap.add_argument("--build-dir", default="", help="keep the rebuilt reports here (so a lost push race can re-stage them)")
    ap.add_argument("--stage-only", action="store_true", help="only re-stage reports already in --build-dir onto --site")
    a = ap.parse_args()
    site, data = Path(a.site).resolve(), Path(a.data).resolve()
    if a.stage_only:  # after a rejected push: site was reset to the remote; add our already-built versions again
        from . import publish
        cfg = {"enabled": True, "repo": _repo(), "branch": "gh-pages"}
        for out in sorted(Path(a.build_dir).iterdir()):
            if (out / "index.html").exists():
                print(out.name, publish.stage_folder(out, site, cfg), flush=True)
        publish.finalize(site, cfg)
        return 0

    # private runtime data -> where the code expects it
    (ROOT / "data").mkdir(exist_ok=True)
    if (data / "my_aircraft.json").exists():
        shutil.copy2(data / "my_aircraft.json", ROOT / "data" / "my_aircraft.json")
    if (data / "poh").exists():
        shutil.copytree(data / "poh", ROOT / "data" / "poh", dirs_exist_ok=True)
    (ROOT / "data" / "publish.json").write_text(json.dumps({"github_pages": {"enabled": True, "repo": _repo(), "branch": "gh-pages"}}))

    from . import gfa, publish
    from .timefmt import parse_time
    from .tools import run_tool

    inputs = data / "inputs"
    report = a.report.strip()
    if report:
        if not re.fullmatch(r"[A-Za-z0-9_().\-]+", report) or not (inputs / f"{report}.json").exists():
            print(f"Unknown report {report!r}", file=sys.stderr)
            return 2
        targets = [report]
    else:
        now = datetime.now(timezone.utc)
        targets = [f.stem for f in sorted(inputs.glob("*.json"))
                   if parse_time(json.loads(f.read_text())["departure_time"]) + timedelta(hours=3) > now]
    cfg = publish.config()
    async def run_all(tmp: str) -> int:
        bad = 0
        for name in targets:
            args = json.loads((inputs / f"{name}.json").read_text())
            gfa.SHOTS_DIR.mkdir(parents=True, exist_ok=True)
            for shot in (site / name / "shots").glob("*"):  # keep the screenshots the report already has
                shutil.copy2(shot, gfa.SHOTS_DIR / shot.name)
            out = Path(tmp) / name
            args |= {"_out_dir": str(out), "open_in_browser": False, "publish": False}
            try:
                await run_tool("build_briefing_report", args)
                print(name, publish.stage_folder(out, site, cfg), flush=True)
            except Exception as e:
                bad += 1
                print(f"FAILED {name}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        return bad

    if a.build_dir:
        Path(a.build_dir).mkdir(parents=True, exist_ok=True)
        failures = asyncio.run(run_all(str(Path(a.build_dir).resolve())))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            failures = asyncio.run(run_all(tmp))
    publish.finalize(site, cfg)
    return 1 if failures and failures == len(targets) else 0


def _repo() -> str:
    import os
    return os.environ.get("GITHUB_REPOSITORY", "")


if __name__ == "__main__":
    sys.exit(main())
