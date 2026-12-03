"""Publish the HTML briefing reports to GitHub Pages, keeping every version ("prepared as of …").

Branches of the (private) repo:
  gh-pages  the public site: report folders only (index.html = latest, v-<time>.html = earlier versions,
            versions.json, shots/), plus robots.txt / noindex on every page. Never code or data.
  data      private runtime data for the GitHub Actions refresh: my_aircraft.json, poh/*.json and
            inputs/<report>.json (each report's saved inputs). Not served anywhere.
  main      code, incl. .github/workflows/refresh.yml (the "Update with latest weather" button runs it).

A newer copy always wins: a local publish never overwrites a version that GitHub Actions refreshed later.
NOTE: a GitHub Pages site is publicly reachable by anyone with the link; noindex/robots only keep search engines out.

Config: data/publish.json  {"github_pages": {"enabled": true, "repo": "owner/name", "branch": "gh-pages"}}
CLI:    python -m flightplanner.publish
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .report import REPORTS_DIR, write_index

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "data" / "publish.json"
SITE = ROOT / "data" / "pages_site"
PRIVATE = ROOT / "data" / "private_data"
WORKFLOW = "refresh.yml"
NOINDEX = '<meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">'
EXCLUDE_DIRS = {"_superseded"}
EXCLUDE_FILES = {"report_args.json"}
CO_AUTHOR = "\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


def config() -> dict:
    try:
        return json.loads(CONFIG.read_text()).get("github_pages", {})
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def site_url(cfg: dict | None = None) -> str | None:
    cfg = cfg or config()
    if not cfg.get("repo"):
        return None
    owner, name = cfg["repo"].split("/")
    return f"https://{owner.lower()}.github.io/{name}/"


def _git(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], check=check, capture_output=True, text=True)


def checkout(path: Path, repo: str | None, branch: str) -> Path:
    """Up-to-date working copy of `branch` at `path` (created as an orphan branch if it doesn't exist yet).
    With repo=None, `path` is an existing checkout (GitHub Actions) and is used as is."""
    if repo is None:
        return path
    url = f"https://github.com/{repo}.git"
    if not (path / ".git").exists():
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        _git(path, "remote", "add", "origin", url)
    if _git(path, "fetch", "-q", "origin", branch, check=False).returncode == 0:
        _git(path, "checkout", "-q", "-B", branch, f"origin/{branch}")
        _git(path, "reset", "-q", "--hard", f"origin/{branch}")
        _git(path, "clean", "-qfd")
    elif _git(path, "rev-parse", "--verify", "-q", branch, check=False).returncode != 0:
        _git(path, "checkout", "-q", "--orphan", branch)
    return path


def push(path: Path, branch: str, message: str) -> bool:
    _git(path, "add", "-A")
    if _git(path, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git(path, "commit", "-q", "-m", message + CO_AUTHOR)
    for _ in range(3):  # someone else (Actions / this Mac) may have pushed meanwhile
        if _git(path, "push", "-q", "origin", f"HEAD:{branch}", check=False).returncode == 0:
            return True
        _git(path, "pull", "-q", "--rebase", "-X", "theirs", "origin", branch, check=False)
    raise RuntimeError(f"Could not push {branch}")


def data_time(html_text: str) -> str | None:
    m = re.search(r'<meta name="fp-data-time" content="([^"]+)"', html_text)
    return m.group(1) if m else None


def _stamp(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def _prepare(html_text: str, cfg: dict, folder: str | None) -> str:
    head = NOINDEX
    if folder and cfg.get("repo"):
        head += ("<script>window.FP_PAGES=" + json.dumps({"repo": cfg["repo"], "workflow": WORKFLOW, "ref": "main",
                                                          "report": folder}) + "</script>")
    if NOINDEX not in html_text:
        html_text = re.sub(r"<head>", "<head>" + head, html_text, count=1)
    return html_text.replace("Local reports · this computer only", "Flight briefings")


def _write_versions(dst: Path) -> None:
    vs = []
    for f in sorted(dst.glob("v-*.html")) + [dst / "index.html"]:
        t = data_time(f.read_text(errors="ignore"))
        if t:
            vs.append({"file": f.name, "data_time": t})
    (dst / "versions.json").write_text(json.dumps(sorted(vs, key=lambda v: v["data_time"]), indent=1))


def stage_folder(src: Path, site: Path, cfg: dict) -> str:
    """Put one report folder on the site. Returns new / updated / unchanged / site-newer."""
    dst = site / src.name
    new = (src / "index.html").read_text(errors="ignore")
    new_t = data_time(new)
    status = "new"
    if (dst / "index.html").exists():
        old = (dst / "index.html").read_text(errors="ignore")
        old_t = data_time(old)
        if new_t is None or (old_t is not None and new_t <= old_t):
            return "unchanged" if new_t == old_t or new_t is None else "site-newer"
        if not old_t:  # page from before version stamps: date it by its file time so it's kept, not lost
            m = re.match(r"(\d{8}_\d{4})_", dst.name)  # folder names start with the build time (US Eastern)
            if m:
                from .timefmt import ET
                old_t = datetime.strptime(m.group(1), "%Y%m%d_%H%M").replace(tzinfo=ET).astimezone(timezone.utc).isoformat(timespec="seconds")
            else:
                old_t = datetime.fromtimestamp((dst / "index.html").stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            old = re.sub(r"<head>", f'<head><meta name="fp-data-time" content="{old_t}">', old, count=1)
            (dst / "index.html").write_text(old)
        (dst / "index.html").rename(dst / f"v-{_stamp(old_t)}.html")  # keep the previous version next to the new one
        status = "updated"
    dst.mkdir(parents=True, exist_ok=True)
    for f in src.rglob("*"):
        rel = f.relative_to(src)
        if f.is_dir() or f.name in EXCLUDE_FILES or rel == Path("index.html"):
            continue
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst / rel)
    refreshable = (src / "report_args.json").exists()  # the Actions refresh needs the saved inputs
    (dst / "index.html").write_text(_prepare(new, cfg, src.name if refreshable else None))
    _write_versions(dst)
    return status


def finalize(site: Path, cfg: dict) -> None:
    write_index(site)
    root = site / "index.html"
    root.write_text(_prepare(root.read_text(), cfg, None))
    (site / "robots.txt").write_text("User-agent: *\nDisallow: /\n")
    (site / ".nojekyll").write_text("")


def sync_private_data(cfg: dict, private: Path, repo: str | None) -> bool:
    """Aircraft profile, POH data and report inputs -> the private `data` branch (for the Actions refresh)."""
    checkout(private, repo, "data")
    if (ROOT / "data" / "my_aircraft.json").exists():
        shutil.copy2(ROOT / "data" / "my_aircraft.json", private / "my_aircraft.json")
    if (ROOT / "data" / "poh").exists():
        shutil.copytree(ROOT / "data" / "poh", private / "poh", dirs_exist_ok=True)
    (private / "inputs").mkdir(exist_ok=True)
    for d in REPORTS_DIR.iterdir():
        if d.is_dir() and d.name not in EXCLUDE_DIRS and (d / "report_args.json").exists():
            shutil.copy2(d / "report_args.json", private / "inputs" / f"{d.name}.json")
    (private / "README.md").write_text("Private runtime data for the flight-briefing refresh workflow. Not published.\n")
    return push(private, "data", "Sync briefing inputs")


def publish(message: str = "Update flight briefings") -> dict:
    cfg = config()
    if not cfg.get("enabled"):
        return {"published": False, "reason": "GitHub Pages publishing is off (data/publish.json)."}
    repo, branch = cfg["repo"], cfg.get("branch", "gh-pages")
    sync_private_data(cfg, PRIVATE, repo)
    checkout(SITE, repo, branch)
    results = {}
    for src in sorted(REPORTS_DIR.iterdir()):
        if src.is_dir() and src.name not in EXCLUDE_DIRS and (src / "index.html").exists():
            results[src.name] = stage_folder(src, SITE, cfg)
    finalize(SITE, cfg)
    pushed = push(SITE, branch, message)
    changed = {k: v for k, v in results.items() if v not in ("unchanged",)}
    return {"published": True, "pushed": pushed, "changes": changed, "url": site_url(cfg),
            "note": "Public to anyone with the link; noindex + robots.txt keep search engines out."}


def main() -> None:
    print(json.dumps(publish(), indent=1))


if __name__ == "__main__":
    main()
