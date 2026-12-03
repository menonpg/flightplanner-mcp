"""Rebuild saved briefing reports in place with the latest weather, winds and FAA data.

    python -m flightplanner.refresh            # every report whose flight hasn't happened yet
    python -m flightplanner.refresh <folder>…  # specific report folders
    python -m flightplanner.refresh --all      # every report that has saved inputs

The written verdict and stage notes are kept as they were (the page shows when they were written). Everything
the model computes — side view, VFR/icing table, slider ratings, nav log, fuel, radio times, stops — is redone.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .report import REPORTS_DIR, write_index
from .timefmt import parse_time


def _targets(argv: list[str]) -> list[Path]:
    if argv and argv[0] != "--all":
        return [Path(a).resolve() for a in argv]
    dirs = [d for d in REPORTS_DIR.iterdir() if (d / "report_args.json").exists()]
    if argv and argv[0] == "--all":
        return sorted(dirs)
    now = datetime.now(timezone.utc)
    return sorted(d for d in dirs if parse_time(json.loads((d / "report_args.json").read_text())["departure_time"])
                  + timedelta(hours=3) > now)


async def refresh(dirs: list[Path]) -> list[dict]:
    from .tools import run_tool
    out = []
    for d in dirs:
        args = json.loads((d / "report_args.json").read_text())
        args |= {"_out_dir": str(d), "open_in_browser": False}
        try:
            res = await run_tool("build_briefing_report", args | {"publish": False})
            out.append({"report": str(d), "ok": True, "saved": res.data["saved"]})
        except Exception as e:  # keep going; report which ones failed
            out.append({"report": str(d), "ok": False, "error": f"{type(e).__name__}: {e}"})
    write_index()
    if any(r["ok"] for r in out):
        from . import publish
        try:
            out.append({"github_pages": await asyncio.to_thread(publish.publish, "Refresh briefings")})
        except Exception as e:
            out.append({"github_pages": {"published": False, "error": f"{type(e).__name__}: {e}"}})
    return out


def main() -> None:
    dirs = _targets(sys.argv[1:])
    if not dirs:
        print("No upcoming reports with saved inputs.")
        return
    for r in asyncio.run(refresh(dirs)):
        if "github_pages" in r:
            print("github pages:", r["github_pages"])
            continue
        print(("refreshed " if r["ok"] else "FAILED    ") + r["report"] + ("" if r["ok"] else "  " + r["error"]))


if __name__ == "__main__":
    main()
