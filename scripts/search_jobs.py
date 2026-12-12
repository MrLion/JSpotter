#!/usr/bin/env python3
"""Job search orchestrator — Adzuna first, LinkedIn guest sweep as fallback.

Adzuna is the primary source (REST API, stable response shape), LinkedIn's guest
API is the fallback for when Adzuna returns nothing. Either way this script writes
the canonical extract the rest of the pipeline reads:

    output/linkedin_extract.json   (name kept for compatibility)
    output/search_status.json      (ok / reason / raw / kept / source / at)

Exit codes: 0 = search completed (with jobs or with a successful empty result),
1 = both sources failed (previous extract preserved, nothing journaled).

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
    """Primary source: Adzuna REST API via scripts/search_adzuna.py.

    Returns (jobs, ok, error). An empty list with ok=True is a successful
    search that found nothing; ok=False means the source itself failed.
    """
    extract = li.OUTPUT_DIR / "adzuna_extract.json"
    if extract.exists():
        extract.unlink()  # never read a stale file and call it fresh
    script = Path(__file__).parent / "search_adzuna.py"
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    for line in (result.stdout or "").strip().splitlines()[-3:]:
        print(f"  [adzuna] {line}")
    if result.returncode != 0:
        err = (result.stderr or "").strip().splitlines()
        out_lines = (result.stdout or "").strip().splitlines()
        detail = err[-1] if err else (out_lines[-1] if out_lines else "no output")
        print(f"  [adzuna] failed (exit {result.returncode}): {detail}")
        return [], False, f"Adzuna exit {result.returncode}: {detail}"
    if not extract.exists():
        print("  [adzuna] produced no extract file")
        return [], False, "Adzuna produced no extract file"
    try:
        with open(extract) as f:
            jobs = json.load(f)
        if not isinstance(jobs, list):
            raise ValueError("extract is not a list")
    except Exception as exc:
        print(f"  [adzuna] could not read extract: {exc}")
        return [], False, f"Adzuna extract unreadable: {exc}"
    for job in jobs:
        job.setdefault("search_mode", "usa")
    print(f"  [adzuna] {len(jobs)} jobs")
    return jobs, True, ""


def run_linkedin(config, keywords):
    """Fallback source: LinkedIn guest API sweep, one pass per configured location.

    Returns (jobs, ok, error). An empty list with ok=True is a successful
    search that found nothing; ok=False means the source itself failed.
    """
    jobs = []
    try:
        for loc in config.get("search", {}).get("locations", []):
            location = loc.get("linkedin_filter", loc.get("name", "United States"))
            mode = "remote" if loc.get("remote_only") else str(loc.get("name", "usa")).lower()
            print(f"  [linkedin] searching {location} (mode: {mode})", flush=True)
            for job in li.fetch_jobs_from_guest_api(keywords, location, strict=True):
                job["search_mode"] = mode
                jobs.append(job)
    except Exception as exc:
        print(f"  [linkedin] failed: {exc}", flush=True)
        return jobs, bool(jobs), str(exc)
    print(f"  [linkedin] {len(jobs)} jobs")
    return jobs, True, ""


def resolve_sources(config, keywords):
    """Run primary then fallback and classify the outcome.

    Zero jobs from a source that worked is a successful empty search, not a
    failure. The search fails only when both sources error.
    """
    adzuna_jobs, adzuna_ok, adzuna_error = run_adzuna()
    if adzuna_ok and adzuna_jobs:
        return {"jobs": adzuna_jobs, "source": "adzuna", "raw": len(adzuna_jobs),
                "ok": True, "reason": ""}

    linkedin_jobs, linkedin_ok, linkedin_error = run_linkedin(config, keywords)
    if adzuna_jobs:
        jobs, source = adzuna_jobs, "adzuna"
    elif linkedin_jobs:
        jobs, source = linkedin_jobs, "linkedin"
    else:
        jobs = []
        source = ("adzuna+linkedin" if adzuna_ok and linkedin_ok else
                  "adzuna" if adzuna_ok else
                  "linkedin" if linkedin_ok else "none")

    if jobs:
        return {"jobs": jobs, "source": source, "raw": len(jobs),
                "ok": True, "reason": ""}

    if adzuna_ok or linkedin_ok:
        reason = "no new jobs"
        if not adzuna_ok:
            reason += f" (Adzuna unavailable: {adzuna_error})"
        if not linkedin_ok:
            reason += f" (LinkedIn unavailable: {linkedin_error})"
        return {"jobs": [], "source": source, "raw": 0,
                "ok": True, "reason": reason}

    reason = f"both sources failed: Adzuna: {adzuna_error}; LinkedIn: {linkedin_error}"
    return {"jobs": [], "source": "none", "raw": 0, "ok": False, "reason": reason}


def _write_empty_result(date_str, source, raw_total, reason):
    """A successful search that produced nothing to journal."""
    print(f"Search completed: {reason}; nothing to journal.")
    csv_path = li.save_csv([], date_str)
    md_path = li.save_markdown([], date_str)
    json_path = li.save_raw_json([], date_str)
    with open(li.OUTPUT_DIR / CANONICAL_EXTRACT, "w") as f:
        json.dump([], f, indent=2)
    print("Saved empty result:")
    print(f"  CSV:  {csv_path}")
    print(f"  MD:   {md_path}")
    print(f"  JSON: {json_path}")
    print(f"  EXTRACT: {li.OUTPUT_DIR / CANONICAL_EXTRACT}")
    li.write_status(True, reason, raw_total, 0, source)


def main():
    config = li.load_config()
    keywords = config.get("search", {}).get("keywords", "")
    if not keywords:
        print("ERROR: search.keywords not found in config.json")
        sys.exit(1)

    date_str = li.datetime.now().strftime("%Y-%m-%d")

    print("Primary source: Adzuna", flush=True)
    resolved = resolve_sources(config, keywords)
    jobs = resolved["jobs"]
    source = resolved["source"]
    raw_total = resolved["raw"]

    if not resolved["ok"]:
        reason = resolved["reason"]
        print(f"SEARCH FAILED — {reason}")
        print("Keeping the previous extract in place; nothing was journaled.")
        li.write_status(False, reason, raw_total, 0, source)
        sys.exit(1)

    if not jobs:
        _write_empty_result(date_str, source, raw_total, resolved["reason"] or "no new jobs")
        return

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
        _write_empty_result(date_str, source, raw_total, "no jobs matched filters")
        return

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
