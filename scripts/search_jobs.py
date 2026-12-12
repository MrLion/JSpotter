#!/usr/bin/env python3
"""Job search orchestrator — Adzuna first, LinkedIn guest sweep as fallback.

Adzuna is the primary source (REST API, stable response shape), LinkedIn's guest
API is the fallback for when Adzuna returns nothing. Either way this script writes
the canonical extract the rest of the pipeline reads:

    output/linkedin_extract.json   (name kept for compatibility)
    output/search_status.json      (ok / reason / raw / kept / source / at)

Exit codes: 0 = jobs found, 1 = both sources empty (previous extract preserved,
nothing journaled).

Usage:
  python3 scripts/search_jobs.py
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import search_linkedin as li  # reuse parsing, persistence and status helpers

CANONICAL_EXTRACT = "linkedin_extract.json"


def run_adzuna():
    """Primary source: Adzuna REST API via scripts/search_adzuna.py."""
    extract = li.OUTPUT_DIR / "adzuna_extract.json"
    if extract.exists():
        extract.unlink()  # never read a stale file and call it fresh
    script = Path(__file__).parent / "search_adzuna.py"
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    for line in (result.stdout or "").strip().splitlines()[-3:]:
        print(f"  [adzuna] {line}")
    if result.returncode != 0:
        err = (result.stderr or "").strip().splitlines()
        print(f"  [adzuna] failed (exit {result.returncode}): {err[-1] if err else 'no stderr'}")
        return []
    if not extract.exists():
        print("  [adzuna] produced no extract file")
        return []
    try:
        with open(extract) as f:
            jobs = json.load(f)
    except Exception as exc:
        print(f"  [adzuna] could not read extract: {exc}")
        return []
    for job in jobs:
        job.setdefault("search_mode", "usa")
    print(f"  [adzuna] {len(jobs)} jobs")
    return jobs


def run_linkedin(config, keywords):
    """Fallback source: LinkedIn guest API sweep, one pass per configured location."""
    jobs = []
    for loc in config.get("search", {}).get("locations", []):
        location = loc.get("linkedin_filter", loc.get("name", "United States"))
        mode = "remote" if loc.get("remote_only") else str(loc.get("name", "usa")).lower()
        print(f"  [linkedin] searching {location} (mode: {mode})", flush=True)
        for job in li.fetch_jobs_from_guest_api(keywords, location):
            job["search_mode"] = mode
            jobs.append(job)
    print(f"  [linkedin] {len(jobs)} jobs")
    return jobs


def main():
    config = li.load_config()
    keywords = config.get("search", {}).get("keywords", "")
    if not keywords:
        print("ERROR: search.keywords not found in config.json")
        sys.exit(1)

    date_str = li.datetime.now().strftime("%Y-%m-%d")

    print("Primary source: Adzuna", flush=True)
    jobs = run_adzuna()
    source = "adzuna"
    raw_total = len(jobs)

    if not jobs:
        print("[warn] Adzuna returned nothing — falling back to LinkedIn guest API", flush=True)
        jobs = run_linkedin(config, keywords)
        source = "linkedin"
        raw_total = len(jobs)

    jobs = li.dedupe_jobs(jobs)
    jobs = li.filter_by_keywords(jobs, keywords, config)

    # Adzuna lists one role under several URLs; collapse by company + title so
    # the extract (and the report built from it) doesn't repeat the same opening.
    seen_role, unique = set(), []
    for job in jobs:
        key = (str(job.get("company", "")).strip().lower(),
               str(job.get("title", "")).strip().lower())
        if key in seen_role:
            continue
        seen_role.add(key)
        unique.append(job)
    if len(unique) != len(jobs):
        print(f"  collapsed {len(jobs) - len(unique)} duplicate company+title rows")
    jobs = unique

    cap = int(config.get("search", {}).get("max_results_per_search", 70) or 70)
    if len(jobs) > cap:
        print(f"  capping {len(jobs)} jobs to {cap}")
        jobs = jobs[:cap]

    print(f"After dedup + filter + cap: {len(jobs)} jobs (source: {source})")

    if not jobs:
        reason = f"no jobs: adzuna and linkedin both returned nothing usable (raw={raw_total})"
        print(f"SEARCH FAILED — {reason}")
        print("Keeping the previous extract in place; nothing was journaled.")
        li.write_status(False, reason, raw_total, 0, source)
        sys.exit(1)

    csv_path = li.save_csv(jobs, date_str)
    md_path = li.save_markdown(jobs, date_str)
    json_path = li.save_raw_json(jobs, date_str)

    with open(li.OUTPUT_DIR / CANONICAL_EXTRACT, "w") as f:
        json.dump(jobs, f, indent=2)

    print("Saved:")
    print(f"  CSV:  {csv_path}")
    print(f"  MD:   {md_path}")
    print(f"  JSON: {json_path}")
    print(f"  EXTRACT: {li.OUTPUT_DIR / CANONICAL_EXTRACT}")
    li.write_status(True, "", raw_total, len(jobs), source)


if __name__ == "__main__":
    main()
