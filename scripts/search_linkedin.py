#!/usr/bin/env python3
"""
LinkedIn Jobs Search Pipeline — guest API, no browser/login required.

Searches LinkedIn Jobs for PM roles across every location defined in
config.json → search.locations. Each job is tagged with the search mode
of the location it came from ("boston", "remote", or the location name),
so downstream reporting (CSV/Markdown, journal Source column) can group
by mode.

Extracts job listings via LinkedIn's guest API, outputs CSV + Markdown.

Usage:
  python3 scripts/search_linkedin.py          # fetch fresh jobs via guest API
"""

import argparse
import csv
import html
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).parent.parent
OUTPUT_DIR = BASE_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)
CONFIG_PATH = BASE_DIR / "config.json"

# Guest API pagination endpoint — returns the same <li> job cards as the browser page
GUEST_API = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
             "?keywords={keywords}&location={location}&sortBy=DD&start={start}")


def load_config():
    """Load search config from config.json."""
    with open(CONFIG_PATH) as f:
        return json.load(f)

LI_RE = re.compile(r"<li[^>]*>.*?</li>", re.S)
TITLE_RE = re.compile(r'<h3[^>]*class="[^"]*base-search-card__title[^"]*"[^>]*>(.*?)</h3>', re.S)
COMPANY_RE = re.compile(r'<h4[^>]*class="[^"]*base-search-card__subtitle[^"]*"[^>]*>(.*?)</h4>', re.S)
LOC_RE = re.compile(r'<span[^>]*class="[^"]*job-search-card__location[^"]*"[^>]*>(.*?)</span>', re.S)
LINK_RE = re.compile(r'<a[^>]*class="[^"]*base-card__full-link[^"]*"[^>]*href="([^"]+)"', re.S)
STRIP_RE = re.compile(r"<[^>]+>")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def _clean(s):
    return html.unescape(STRIP_RE.sub(" ", s or "")).strip()


def _curl(url):
    """Returns (http_code, body). Retries with backoff on 999/empty/5xx (LinkedIn throttling)."""
    for attempt in range(4):
        r = subprocess.run(
            ["curl", "-s", "-o", "/dev/stdout", "-w", "\nHTTP_CODE:%{http_code}",
             "--max-time", "40", "-A", UA,
             "-H", "Accept-Language: en-US,en;q=0.9",
             "-H", "Accept: text/html,application/xhtml+xml",
             url],
            capture_output=True, text=True)
        out = r.stdout or ""
        marker = "\nHTTP_CODE:"
        if marker in out:
            body, code_s = out.rsplit(marker, 1)
            try:
                code = int(code_s.strip())
            except ValueError:
                code = 0
        else:
            code, body = 0, out
        if code == 200 and len(body) > 2000:
            return code, body
        print(f"    [warn] attempt {attempt+1}: http={code} bytes={len(body)}", flush=True)
        time.sleep(3 + 3 * attempt)
    # A 200 with a tiny body is a block/throttle page, not a valid empty result.
    return (0 if code == 200 else code), body


def _parse_cards(page_html):
    out = []
    for li in LI_RE.findall(page_html):
        if "jobs/view/" not in li:
            continue
        m = LINK_RE.search(li)
        if not m:
            continue
        url = m.group(1).split("?")[0]
        title = _clean(TITLE_RE.search(li).group(1)) if TITLE_RE.search(li) else ""
        company = _clean(COMPANY_RE.search(li).group(1)) if COMPANY_RE.search(li) else ""
        location = _clean(LOC_RE.search(li).group(1)) if LOC_RE.search(li) else ""
        if title and title != "See who Arcadia has hired for this role":
            out.append({"title": title, "company": company,
                        "location": location, "url": url})
    return out


def fetch_jobs_from_guest_api(keywords, location, max_start=250, strict=False):
    """Fetch job listings from LinkedIn's guest API via curl. No browser needed.

    strict=True raises when the endpoint fails, so the orchestrator can tell a
    source failure apart from a successful search with zero results.
    """
    from urllib.parse import quote
    kw = quote(keywords)
    loc = quote(location)
    all_jobs, seen = [], set()
    for start in range(0, max_start + 1, 25):
        code, htmltxt = _curl(GUEST_API.format(keywords=kw, location=loc, start=start))
        if code != 200:
            msg = f"start={start}: giving up after retries (http={code})"
            if strict:
                raise RuntimeError(msg)
            print(f"    [warn] {msg}", flush=True)
            break
        cards = _parse_cards(htmltxt)
        for c in cards:
            if c["url"] not in seen:
                seen.add(c["url"])
                all_jobs.append(c)
        print(f"  start={start}: {len(cards)} cards, total unique {len(all_jobs)}", flush=True)
        if len(cards) < 10:  # page exhausted / blocked
            break
        time.sleep(1.5)
    return all_jobs


def dedupe_jobs(jobs):
    """Remove duplicate jobs by URL."""
    seen = set()
    unique = []
    for j in jobs:
        key = j.get("url", "")
        if key and key not in seen:
            seen.add(key)
            unique.append(j)
    return unique


def filter_by_keywords(jobs, keywords, config):
    """Soft filter: keep product management roles based on config title_filter_terms."""
    terms = config.get("search", {}).get("title_filter_terms")
    if not terms:
        raise ValueError("search.title_filter_terms not found in config.json")
    filtered = []
    for j in jobs:
        title_lower = j.get("title", "").lower()
        if "product" in title_lower and any(term in title_lower for term in terms):
            filtered.append(j)
    return filtered


def save_csv(jobs, date_str):
    """Save jobs to CSV."""
    filename = OUTPUT_DIR / f"linkedin_jobs_{date_str}.csv"
    with open(filename, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "date_found", "search_mode", "company", "title", "location", "url"
        ])
        writer.writeheader()
        for j in jobs:
            writer.writerow({
                "date_found": date_str,
                "search_mode": j.get("search_mode", ""),
                "company": j.get("company", ""),
                "title": j.get("title", ""),
                "location": j.get("location", ""),
                "url": j.get("url", ""),
            })
    return filename


def save_markdown(jobs, date_str):
    """Save jobs to markdown summary grouped by company."""
    filename = OUTPUT_DIR / f"linkedin_jobs_{date_str}.md"
    with open(filename, "w") as f:
        f.write(f"# LinkedIn Job Search Results — {date_str}\n\n")
        f.write(f"**{len(jobs)} jobs found**\n\n")
        
        # Split by mode
        boston_jobs = [j for j in jobs if j.get("search_mode") == "boston"]
        remote_jobs = [j for j in jobs if j.get("search_mode") == "remote"]
        
        for mode_name, mode_jobs in [("Greater Boston", boston_jobs), ("Remote USA", remote_jobs)]:
            if not mode_jobs:
                continue
            f.write(f"---\n\n## {mode_name} ({len(mode_jobs)} jobs)\n\n")
            
            # Group by company
            by_company = {}
            for j in mode_jobs:
                company = j.get("company", "Unknown")
                by_company.setdefault(company, []).append(j)
            
            for company in sorted(by_company.keys()):
                company_jobs = by_company[company]
                f.write(f"### {company}\n\n")
                for j in company_jobs:
                    f.write(f"- **{j['title']}**\n")
                    f.write(f"  - Location: {j.get('location', 'N/A')}\n")
                    f.write(f"  - URL: {j['url']}\n\n")
    
    return filename


def save_raw_json(jobs, date_str):
    """Save raw JSON for downstream processing (scoring, etc)."""
    filename = OUTPUT_DIR / f"linkedin_jobs_{date_str}.json"
    with open(filename, "w") as f:
        json.dump(jobs, f, indent=2)
    return filename


STATUS_PATH = OUTPUT_DIR / "search_status.json"


def write_status(ok, reason="", raw=0, kept=0, source="linkedin"):
    """Record the outcome of a search so the daily runner can react to a
    failed run instead of silently journaling an empty result."""
    payload = {"ok": bool(ok), "reason": reason, "raw": raw, "kept": kept,
               "source": source, "at": datetime.now().isoformat(timespec="seconds")}
    with open(STATUS_PATH, "w") as f:
        json.dump(payload, f, indent=2)


def run_adzuna_fallback():
    """Secondary source: Adzuna REST API (no browser). Returns job records in
    the same shape as the LinkedIn cards, or [] when it also comes up empty."""
    script = Path(__file__).parent / "search_adzuna.py"
    extract = OUTPUT_DIR / "adzuna_extract.json"
    if extract.exists():
        extract.unlink()  # never read a stale file and call it fresh
    print("  [fallback] running Adzuna search...", flush=True)
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    for line in (result.stdout or "").strip().splitlines()[-4:]:
        print(f"  [adzuna] {line}")
    if result.returncode != 0:
        err = (result.stderr or "").strip().splitlines()
        print(f"  [fallback] Adzuna failed (exit {result.returncode}): {err[-1] if err else 'no stderr'}")
        return []
    if not extract.exists():
        print("  [fallback] Adzuna produced no extract file")
        return []
    try:
        with open(extract) as f:
            jobs = json.load(f)
    except Exception as exc:
        print(f"  [fallback] could not read Adzuna extract: {exc}")
        return []
    print(f"  [fallback] Adzuna returned {len(jobs)} jobs")
    return jobs


def main():
    config = load_config()

    search_config = config.get("search", {})
    if not search_config.get("keywords"):
        print("ERROR: search.keywords not found in config.json")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="LinkedIn Jobs Search Pipeline")
    parser.add_argument("--keywords", default=search_config["keywords"], help="Search keywords")
    args = parser.parse_args()

    date_str = datetime.now().strftime("%Y-%m-%d")

    # Fetch fresh listings from LinkedIn's guest API (no browser needed),
    # tagging each job with the search mode of the location it came from.
    print("Fetching jobs from LinkedIn guest API...")
    jobs = []
    for loc in config.get("search", {}).get("locations", []):
        location_str = loc.get("linkedin_filter", loc.get("name", "United States"))
        search_mode = "remote" if loc.get("remote_only") else str(loc.get("name", "boston")).lower()
        print(f"  Searching: {location_str} (mode: {search_mode})")
        for job in fetch_jobs_from_guest_api(args.keywords, location_str):
            job["search_mode"] = search_mode
            jobs.append(job)
    raw_total = len(jobs)
    print(f"Fetched {raw_total} raw jobs")

    source = "linkedin"
    # LinkedIn returns nothing when it throttles or changes its card markup.
    # Fall back to Adzuna rather than writing an empty extract that the rest of
    # the pipeline would treat as "no new roles today".
    if raw_total == 0:
        print("[error] LinkedIn search returned no job cards — switching to fallback source", flush=True)
        fallback_jobs = run_adzuna_fallback()
        for job in fallback_jobs:
            job.setdefault("search_mode", "usa")
        jobs = fallback_jobs
        source = "adzuna"

    # Process extracted jobs
    jobs = dedupe_jobs(jobs)
    jobs = filter_by_keywords(jobs, args.keywords, config)

    # A fallback source returns far more than a LinkedIn page sweep; cap it so
    # downstream pre-scoring does not fetch hundreds of descriptions in one run.
    if source == "adzuna":
        cap = int(config.get("search", {}).get("max_results_per_search", 70) or 70)
        if len(jobs) > cap:
            print(f"  [fallback] capping {len(jobs)} fallback jobs to {cap}")
            jobs = jobs[:cap]

    print(f"After dedup + filter: {len(jobs)} jobs (source: {source})")

    if not jobs:
        reason = (f"search failed: LinkedIn returned {raw_total} cards and the "
                  f"{source} fallback produced nothing usable")
        print(f"SEARCH FAILED — {reason}")
        print("Keeping the previous extract in place; nothing was journaled.")
        write_status(False, reason, raw_total, 0, source)
        sys.exit(1)
    
    csv_path = save_csv(jobs, date_str)
    md_path = save_markdown(jobs, date_str)
    json_path = save_raw_json(jobs, date_str)
    
    # Also write the canonical extract file the journal reads
    with open(OUTPUT_DIR / "linkedin_extract.json", "w") as f:
        json.dump(jobs, f, indent=2)
    
    print(f"\nSaved:")
    print(f"  CSV:  {csv_path}")
    print(f"  MD:   {md_path}")
    print(f"  JSON: {json_path}")
    print(f"  EXTRACT: {OUTPUT_DIR / 'linkedin_extract.json'}")
    write_status(True, "", raw_total, len(jobs), source)


if __name__ == "__main__":
    main()
