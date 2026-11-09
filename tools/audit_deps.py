"""Dependency safety check: every package pinned in uv.lock, plus optional extra package names.

For each package/version it reports PyPI metadata (source repo, license, yanked), known
vulnerabilities (PyPI's per-version advisories and an OSV batch query) and whether the wheel has a
PEP 740 provenance attestation (built and published by CI from the named repository).
Standard library only; it sends package names and versions to pypi.org and api.osv.dev.

    uv run --no-project python tools/audit_deps.py [extra-package ...]

Exit code 1 if any package is yanked or has a known vulnerability.
"""

from __future__ import annotations

import json
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

LOCK = Path(__file__).resolve().parents[1] / "uv.lock"
HEADERS = {"User-Agent": "cs2hd-dependency-audit"}


def get_json(url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = HEADERS | ({"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"_status": e.code}


def pick_wheel(files: list[dict]) -> dict | None:
    wheels = [f for f in files if f["filename"].endswith(".whl")]
    for test in (lambda n: "win_amd64" in n and ("cp312" in n or "abi3" in n), lambda n: n.endswith("none-any.whl")):
        found = next((f for f in wheels if test(f["filename"])), None)
        if found:
            return found
    return wheels[0] if wheels else (files[0] if files else None)


def main() -> int:
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8"))
    packages = sorted({(p["name"], p["version"]) for p in lock["package"] if "registry" in p.get("source", {})})
    for name in sys.argv[1:]:
        packages.append((name, get_json(f"https://pypi.org/pypi/{name}/json")["info"]["version"]))

    queries = [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in packages]
    osv = get_json("https://api.osv.dev/v1/querybatch", {"queries": queries}).get("results", [])

    problems = 0
    print(f"{'package':20} {'version':10} {'vulns':8} {'provenance':34} {'license':28} source")
    for (name, version), osv_result in zip(packages, osv):
        meta = get_json(f"https://pypi.org/pypi/{name}/{version}/json")
        info = meta.get("info", {})
        vulns = sorted({v["id"] for v in osv_result.get("vulns", [])} | {v["id"] for v in meta.get("vulnerabilities", [])})
        wheel = pick_wheel(meta.get("urls", []))
        provenance = "-"
        if wheel:
            p = get_json(f"https://pypi.org/integrity/{name}/{version}/{wheel['filename']}/provenance")
            repos = {b["publisher"].get("repository", "?") for b in p.get("attestation_bundles", [])}
            provenance = ", ".join(sorted(repos)) if repos else "none"
        urls = info.get("project_urls") or {}
        source = next((u for u in urls.values() if "github.com" in u or "gitlab" in u), info.get("home_page") or "?")
        license_ = (
            info.get("license_expression")
            or next((c.split(" :: ")[-1] for c in info.get("classifiers", []) if c.startswith("License")), None)
            or ((info.get("license") or "").strip().splitlines() or ["?"])[0]
        )
        yanked = info.get("yanked", False)
        problems += bool(vulns) + bool(yanked)
        status = ",".join(vulns) if vulns else ("YANKED" if yanked else "none")
        print(f"{name:20} {version:10} {status:8} {provenance:34} {license_[:28]:28} {source}")
    print(f"\n{len(packages)} packages, {problems} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
