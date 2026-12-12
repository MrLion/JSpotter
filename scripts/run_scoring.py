#!/usr/bin/env python3
"""
Full pipeline: fetch descriptions for unscored jobs → calculate scores → update journal.

Run after adding new jobs to journal.xlsx via journal.py --add.
This script finds jobs with no match score, fetches their descriptions, 
and calculates all scoring fields.

Usage:
  python3 run_scoring.py
"""

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed


def parse_work_mode(desc):
    """Best-effort work-mode classification from JD text.
    Priority: remote > hybrid > onsite. Blank when the JD doesn't state it.
    """
    if not desc:
        return ""
    t = desc.lower()
    if re.search(r"\bremote\b|work from home|\bwfh\b|remote-first|remote friendly", t):
        return "Remote"
    if re.search(r"\bhybrid\b", t):
        return "Hybrid"
    if re.search(r"on-?site|in-?office|in office", t):
        return "On-site"
    return ""


try:
    from openpyxl import load_workbook
    from openpyxl.styles import PatternFill
except ImportError:
    print("openpyxl required")
    sys.exit(1)

BASE_DIR = Path(__file__).parent.parent
JOURNAL = BASE_DIR / "journal.xlsx"
PROFILE_PATH = BASE_DIR / "resume" / "MASTER_PROFILE.md"
DESCS_DIR = BASE_DIR / "output"
CONFIG_PATH = BASE_DIR / "config.json"

# Import scoring algorithms
sys.path.insert(0, str(BASE_DIR))
from ats_score import calculate_ats_score
from match_score import calculate_match_score
from hard_constraints import check_hard_constraints, extract_salary_range
from journal import JOBS_COL_INDEX

PRIORITY_COLORS = {
    'High': PatternFill(start_color='FFD7D7', end_color='FFD7D7', fill_type='solid'),
    'Medium': PatternFill(start_color='FFF2CC', end_color='FFF2CC', fill_type='solid'),
    'Low': PatternFill(start_color='D9EAD3', end_color='D9EAD3', fill_type='solid'),
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_job_description(url, timeout=20):
    try:
        result = subprocess.run(
            ["curl", "-s", "-L", "--max-time", str(timeout),
             "-H", f"User-Agent: {HEADERS['User-Agent']}",
             "-H", f"Accept: {HEADERS['Accept']}",
             "-H", f"Accept-Language: {HEADERS['Accept-Language']}",
             url],
            capture_output=True, text=True, timeout=timeout + 5
        )
        html = result.stdout
        if not html or len(html) < 1000:
            return None

        match = re.search(
            r'<div class="description__text[^"]*"[^>]*>(.*?)</div>\s*</section>',
            html, re.DOTALL
        )
        if match:
            # Preserve block structure: block-level tags become newlines so
            # downstream requirement parsing can use section boundaries.
            text = re.sub(r'</(?:p|div|li|ul|ol|h[1-6]|section|article)\s*>', '\n', match.group(1), flags=re.I)
            text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
            text = re.sub(r'<[^>]+>', ' ', text)
            text = '\n'.join(re.sub(r'\s+', ' ', line).strip() for line in text.split('\n'))
            text = re.sub(r'\n{2,}', '\n', text).strip()
            text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
            if len(text) > 50:
                return text

        # Fallback: JSON-LD
        match2 = re.search(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
        if match2:
            text = match2.group(1).replace('\\n', '\n').replace('\\"', '"')
            text = re.sub(r'<[^>]+>', ' ', text)
            text = re.sub(r'\\u003c[^>]*\\u003e', ' ', text)
            text = re.sub(r'\s+', ' ', text).strip()
            if len(text) > 50:
                return text

        # Fallback: LinkedIn guest API. Some postings (e.g. Amazon) render no
        # description to a signed-out curl, but the guest endpoint still serves
        # the body. Without this the job lands in the journal as an unscored 0/0
        # row that reads like a real score of zero.
        return fetch_linkedin_guest(url, timeout)
    except Exception:
        return None


LINKEDIN_GUEST_API = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"


def _clean_html_block(fragment):
    """Flatten an HTML fragment, keeping block boundaries as newlines."""
    text = re.sub(r'</(?:p|div|li|ul|ol|h[1-6]|section|article)\s*>', '\n', fragment, flags=re.I)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = '\n'.join(re.sub(r'\s+', ' ', line).strip() for line in text.split('\n'))
    text = re.sub(r'\n{2,}', '\n', text).strip()
    return text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')


def fetch_linkedin_guest(url, timeout=20):
    """Fetch a LinkedIn job body from the guest API by job id. Returns None for
    non-LinkedIn URLs or when the endpoint yields nothing usable."""
    if 'linkedin.com' not in url:
        return None
    match = (re.search(r'-(\d{6,})(?:[/?#]|$)', url)
             or re.search(r'[?&](?:currentJobId|jobId)=(\d{6,})', url))
    if not match:
        return None
    job_id = match.group(1)
    # 429s are common when several fetches land together, so back off and retry
    # instead of leaving the job unscored.
    for attempt in range(3):
        try:
            result = subprocess.run(
                ["curl", "-s", "-L", "--max-time", str(timeout),
                 "-w", "\nHTTP:%{http_code}",
                 "-H", f"User-Agent: {HEADERS['User-Agent']}",
                 "-H", f"Accept: {HEADERS['Accept']}",
                 "-H", f"Accept-Language: {HEADERS['Accept-Language']}",
                 LINKEDIN_GUEST_API.format(job_id)],
                capture_output=True, text=True, timeout=timeout + 5
            )
            raw = result.stdout or ""
            status = raw.rsplit("HTTP:", 1)[-1].strip() if "HTTP:" in raw else ""
            html = raw.rsplit("\nHTTP:", 1)[0]
            if status == "429" or len(html) < 1000:
                time.sleep(5 * (attempt + 1))
                continue
            block = re.search(
                r'<div class="show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>',
                html, re.DOTALL
            )
            if block:
                text = _clean_html_block(block.group(1))
                if len(text) > 50:
                    return text
            time.sleep(2)
        except Exception:
            time.sleep(2)
    return None



def score_record(job, desc, profile, cfg=None):
    """Score one posting from its description, before it is journaled.

    Returns a dict of journal fields, or {"unscored": reason} when the posting
    cannot be judged — callers must not journal an unscored record.
    """
    cfg = cfg or {}
    high = cfg.get("scoring", {}).get("priority_thresholds", {}).get("high", 80)
    med = cfg.get("scoring", {}).get("priority_thresholds", {}).get("medium", 65)

    if not desc or len(desc) < 50:
        return {"unscored": "description unavailable (page and guest API both empty)"}

    salary_text = str(job.get("salary_estimate") or "")
    if not salary_text.strip():
        parsed = extract_salary_range(desc, cfg.get("hard_constraints", {}).get("salary_sanity"))
        if parsed:
            salary_text = parsed

    try:
        skip, reasons = check_hard_constraints(
            {"title": job.get("title", ""), "location": job.get("location", "")},
            desc, salary_text, cfg)
    except Exception:
        skip, reasons = False, []

    work_mode = parse_work_mode(desc)
    if skip:
        return {"match_score": 0, "ats_score": 0, "missing_skills": "",
                "fit_notes": "SKIPPED — " + "; ".join(reasons), "priority": "Low",
                "salary_estimate": salary_text, "work_mode": work_mode}

    ats_score, _ = calculate_ats_score(desc, profile)
    match_score, details = calculate_match_score(job, desc, profile)
    priority = ("High" if match_score >= high else
                "Medium" if match_score >= med else "Low")
    missing = details.get("missing_domains", [])
    notes = []
    if details.get("matched_domains"):
        notes.append("Strong: " + ", ".join(details["matched_domains"][:3]))
    if missing:
        notes.append("Gap: " + ", ".join(missing[:2]))
    if not notes:
        notes.append("General PM fit")
    return {"match_score": int(match_score), "ats_score": int(ats_score),
            "missing_skills": ", ".join(missing), "fit_notes": " | ".join(notes),
            "priority": priority, "salary_estimate": salary_text, "work_mode": work_mode}


def pre_score_file(path, hold_path=None):
    """Score a search extract before journaling it (score-first ordering).

    Scored records are written back into `path` so journal.py --add --scored-only
    can store them with their scores. Records whose description cannot be
    retrieved are removed from the extract and appended to
    output/unscored_hold.json with the reason, never journaled as zeros.
    """
    cfg = {}
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    with open(path) as f:
        jobs = json.load(f)
    if isinstance(jobs, dict):
        jobs = jobs.get("jobs", [])

    desc_path = DESCS_DIR / "descriptions_cache.json"
    descriptions = {}
    if desc_path.exists():
        try:
            with open(desc_path) as f:
                descriptions = json.load(f)
        except Exception:
            descriptions = {}

    # Sources that ship the description inline (Adzuna) need no fetch at all.
    inline = 0
    for job in jobs:
        own = (job.get("description") or "").strip()
        if job.get("url") and len(own) > 50 and not descriptions.get(job["url"]):
            descriptions[job["url"]] = own
            inline += 1
    if inline:
        print(f"Using {inline} descriptions supplied by the search source")

    to_fetch = [j for j in jobs if j.get("url") and j["url"] not in descriptions]
    print(f"Pre-scoring {len(jobs)} jobs ({len(to_fetch)} need a description)...")
    if to_fetch:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(fetch_job_description, j["url"]): j for j in to_fetch}
            for future in as_completed(futures):
                job = futures[future]
                try:
                    fetched = future.result()
                except Exception:
                    fetched = None
                if fetched:
                    descriptions[job["url"]] = fetched
        with open(desc_path, "w") as f:
            json.dump(descriptions, f, indent=2)

    with open(PROFILE_PATH) as f:
        profile = f.read()

    scored_jobs, held = [], []
    for job in jobs:
        desc = descriptions.get(job.get("url", ""), "")
        result = score_record(job, desc, profile, cfg)
        if result.get("unscored"):
            held.append({**job, "reason": result["unscored"]})
            continue
        job.update(result)
        scored_jobs.append(job)

    with open(path, "w") as f:
        json.dump(scored_jobs, f, indent=2)

    hold = Path(hold_path) if hold_path else DESCS_DIR / "unscored_hold.json"
    previous = []
    if hold.exists():
        try:
            with open(hold) as f:
                previous = json.load(f)
        except Exception:
            previous = []
    seen = {str(item.get("url")) for item in previous}
    previous.extend([h for h in held if str(h.get("url")) not in seen])
    with open(hold, "w") as f:
        json.dump(previous, f, indent=2)

    print(f"Pre-scored {len(scored_jobs)} jobs; {len(held)} held back (no description → {hold})")
    for h in held:
        print(f"  HELD {str(h.get('company',''))[:20]:<20} {str(h.get('title',''))[:36]:<36} {h.get('url','')}")
    return len(scored_jobs), len(held)


def main():
    # Load profile
    with open(PROFILE_PATH) as f:
        profile = f.read()

    # Load existing descriptions cache
    desc_path = DESCS_DIR / "descriptions_cache.json"
    descriptions = {}
    if desc_path.exists():
        with open(desc_path) as f:
            descriptions = json.load(f)
    print(f"Loaded {len(descriptions)} cached descriptions")

    # Load journal and find unscored jobs
    wb = load_workbook(str(JOURNAL))
    ws = wb["Jobs"]

    # Column indexes come from the shared journal definition (single source of truth)
    COL = JOBS_COL_INDEX

    unscored = []
    for row_idx in range(2, ws.max_row + 1):
        match_score = ws.cell(row=row_idx, column=COL["match_score"]).value
        url = ws.cell(row=row_idx, column=COL["url"]).value
        if not url:
            continue
        url = str(url).strip()
        if match_score is None:
            unscored.append({
                "row": row_idx,
                "url": url,
                "title": ws.cell(row=row_idx, column=COL["title"]).value or "",
                "company": ws.cell(row=row_idx, column=COL["company"]).value or "",
                "location": ws.cell(row=row_idx, column=COL["location"]).value or "",
            })

    print(f"Found {len(unscored)} unscored jobs")

    if not unscored:
        print("All jobs already scored. Nothing to do.")
        wb.close()
        return

    # Fetch descriptions for unscored jobs that aren't cached
    to_fetch = [j for j in unscored if j["url"] not in descriptions]
    print(f"Need to fetch {len(to_fetch)} descriptions...")

    if to_fetch:
        with ThreadPoolExecutor(max_workers=2) as executor:
            future_to_job = {
                executor.submit(fetch_job_description, j["url"]): j
                for j in to_fetch
            }
            fetched = 0
            for future in as_completed(future_to_job):
                job = future_to_job[future]
                try:
                    desc = future.result()
                    if desc and job["url"] not in descriptions:
                        descriptions[job["url"]] = desc
                        fetched += 1
                except Exception:
                    pass
                if (fetched + 1) % 5 == 0:
                    print(f"  Fetched {fetched}/{len(to_fetch)}...")

        # Retry failed ones
        still_missing = [j for j in to_fetch if j["url"] not in descriptions]
        if still_missing:
            print(f"  Retrying {len(still_missing)} failed fetches...")
            for j in still_missing:
                desc = fetch_job_description(j["url"], timeout=30)
                if desc and j["url"] not in descriptions:
                    descriptions[j["url"]] = desc
                time.sleep(2)  # slow pacing to avoid LinkedIn rate limits

        # Save updated cache
        with open(desc_path, "w") as f:
            json.dump(descriptions, f, indent=2)
        print(f"  Total descriptions cached: {len(descriptions)}")

    # Score each unscored job
    print(f"\nScoring {len(unscored)} jobs...")
    scored = 0
    unscored_failed = []  # rows with no retrievable description

    # Priority thresholds — read from config once
    try:
        with open(CONFIG_PATH) as _f:
            _cfg = json.load(_f)
        _high_thresh = _cfg.get("scoring", {}).get("priority_thresholds", {}).get("high", 80)
        _med_thresh = _cfg.get("scoring", {}).get("priority_thresholds", {}).get("medium", 65)
        _hard_cfg = _cfg.get("hard_constraints", {})
    except Exception:
        _high_thresh, _med_thresh = 80, 65
        _hard_cfg = {}
        _cfg = {}

    for job in unscored:
        desc = descriptions.get(job["url"], "")
        row_idx = job["row"]

        # Hard-constraint gates — run BEFORE scoring. A failed gate means the
        # job is never scored or prioritized.
        salary_text = str(ws.cell(row=row_idx, column=COL["salary_estimate"]).value or "")
        # If no salary is known yet, parse one from the JD text and backfill
        # the Salary Estimate column (only when empty, so Adzuna's real values
        # are never overwritten).
        if not salary_text.strip() and desc:
            parsed = extract_salary_range(desc, _cfg.get("hard_constraints", {}).get("salary_sanity"))
            if parsed:
                ws.cell(row=row_idx, column=COL["salary_estimate"], value=parsed)
                salary_text = parsed
        _job = {"title": job["title"], "location": job["location"]}
        try:
            skip, skip_reasons = check_hard_constraints(_job, desc, salary_text, _cfg if _hard_cfg else {})
        except Exception as _e:
            print(f"  WARN: gate check failed for row {row_idx}: {_e}")
            skip, skip_reasons = False, []

        if skip:
            reason = "; ".join(skip_reasons)
            ws.cell(row=row_idx, column=COL["match_score"], value=0)
            ws.cell(row=row_idx, column=COL["ats_score"], value=0)
            ws.cell(row=row_idx, column=COL["fit_notes"], value=f"SKIPPED — {reason}")
            ws.cell(row=row_idx, column=COL["priority"], value="Low")
            ws.cell(row=row_idx, column=COL["priority"]).fill = PRIORITY_COLORS["Low"]
            if not ws.cell(row=row_idx, column=COL["status"]).value:
                ws.cell(row=row_idx, column=COL["status"], value="Not Applied")
            print(f"  SKIP {job['company'][:20]:<20} {reason[:80]}")
            continue

        if not desc or len(desc) < 50:
            # No description from any path: leave Match/ATS empty so the next
            # run retries the row, and record why — a 0/0 row reads like a
            # genuine score of zero and silently drops the job.
            ws.cell(row=row_idx, column=COL["fit_notes"]).value = (
                "UNSCORED — job description unavailable (page and guest API both empty); "
                "re-run scoring or paste the JD"
            )
            ws.cell(row=row_idx, column=COL["priority"], value="Low")
            ws.cell(row=row_idx, column=COL["priority"]).fill = PRIORITY_COLORS["Low"]
            if not ws.cell(row=row_idx, column=COL["status"]).value:
                ws.cell(row=row_idx, column=COL["status"], value="Not Applied")
            unscored_failed.append(job)
            print(f"  WARN {job['company'][:20]:<20} description unavailable — left unscored for retry: {job['url']}")
            continue

        # Calculate all scores
        ats_score, ats_details = calculate_ats_score(desc, profile)
        match_score, match_details = calculate_match_score(job, desc, profile)

        if match_score >= _high_thresh:
            priority = "High"
        elif match_score >= _med_thresh:
            priority = "Medium"
        else:
            priority = "Low"

        # Missing skills from match details
        missing = match_details.get("missing_domains", [])
        missing_str = ", ".join(missing) if missing else ""

        # Build fit notes
        notes = []
        if match_details.get("matched_domains"):
            notes.append(f"Strong: {', '.join(match_details['matched_domains'][:3])}")
        if missing:
            notes.append(f"Gap: {', '.join(missing[:2])}")
        if not notes:
            notes.append("General PM fit")
        fit_notes = " | ".join(notes)

        # Write to journal
        ws.cell(row=row_idx, column=COL["match_score"], value=match_score)
        ws.cell(row=row_idx, column=COL["ats_score"], value=ats_score)
        ws.cell(row=row_idx, column=COL["missing_skills"], value=missing_str)
        ws.cell(row=row_idx, column=COL["fit_notes"], value=fit_notes)
        ws.cell(row=row_idx, column=COL["priority"], value=priority)
        ws.cell(row=row_idx, column=COL["priority"]).fill = PRIORITY_COLORS[priority]
        ws.cell(row=row_idx, column=COL["work_mode"], value=parse_work_mode(desc))
        
        # Apply text wrapping for long-text columns
        from openpyxl.styles import Alignment
        wrap = Alignment(wrap_text=True, vertical='top')
        ws.cell(row=row_idx, column=COL["missing_skills"]).alignment = wrap
        ws.cell(row=row_idx, column=COL["fit_notes"]).alignment = wrap

        # Default status
        if not ws.cell(row=row_idx, column=COL["status"]).value:
            ws.cell(row=row_idx, column=COL["status"], value="Not Applied")

        scored += 1
        print(f"  {job['company'][:20]:<20} match={match_score:>3} ats={ats_score:>3}  {priority:<7} {job['title'][:30]}")

    # Ensure auto-filters on all sheets
    from openpyxl.utils import get_column_letter
    for sheet_name in ['Jobs', 'Applications', 'Resume Versions']:
        ws_filter = wb[sheet_name]
        max_col = ws_filter.max_column
        ws_filter.auto_filter.ref = f'A1:{get_column_letter(max_col)}1'
    
    # Color-code company cells by status
    from openpyxl.styles import PatternFill, Font
    green_fill = PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid')
    red_fill = PatternFill(start_color='FFC7CE', end_color='FFC7CE', fill_type='solid')
    yellow_fill = PatternFill(start_color='FFEB9C', end_color='FFEB9C', fill_type='solid')
    grey_fill = PatternFill(start_color='D9D9D9', end_color='D9D9D9', fill_type='solid')
    blue_fill = PatternFill(start_color='B3D9FF', end_color='B3D9FF', fill_type='solid')
    
    for row in ws.iter_rows(min_row=2, max_col=20):
        status_cell = ws.cell(row=row[0].row, column=JOBS_COL_INDEX["status"])
        status = str(status_cell.value).lower() if status_cell.value else ''
        company_cell = row[JOBS_COL_INDEX["company"] - 1]
        
        if 'interview' in status:
            company_cell.fill = blue_fill
            company_cell.font = Font(bold=True)
        elif 'applied' in status and 'not' not in status:
            company_cell.fill = green_fill
            company_cell.font = Font(bold=True)
        elif 'reject' in status:
            company_cell.fill = red_fill
        elif 'closed' in status:
            company_cell.fill = grey_fill
        elif 'not applied' in status or status == '':
            company_cell.fill = yellow_fill
    
    wb.save(str(JOURNAL))
    print(f"Scored {scored} jobs. Journal updated.")

    # Summary
    from collections import Counter
    priorities = Counter()
    for job in unscored:
        desc = descriptions.get(job["url"], "")
        if not desc or len(desc) < 50:
            priorities["Low"] += 1
            continue
        ms, _ = calculate_match_score(job, desc, profile)
        if ms >= _high_thresh:
            priorities["High"] += 1
        elif ms >= _med_thresh:
            priorities["Medium"] += 1
        else:
            priorities["Low"] += 1

    print(f"\nNew jobs priority: High={priorities['High']} Medium={priorities['Medium']} Low={priorities['Low']}")

    if unscored_failed:
        print(f"\n{len(unscored_failed)} job(s) left UNSCORED — no description from page or guest API:")
        for job in unscored_failed:
            print(f"  - {job['company']} — {job['title']} ({job['url']})")
        print("  Match/ATS left empty so the next run retries them.")


if __name__ == "__main__":
    # --jd <job_id|URL>: print the JD text exactly as the scorer sees it,
    # via the same guest-API fetch used for scoring (verify-before-score).
    # --pre-score <extract.json>: score BEFORE journaling; unscoreable records
    # are held back instead of being written as zeros.
    if len(sys.argv) > 2 and sys.argv[1] == "--pre-score":
        pre_score_file(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) > 2 and sys.argv[1] == "--jd":
        target = sys.argv[2].strip()
        url = target if "/" in target else \
            f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{target}"
        text = fetch_job_description(url)
        if text:
            print(text)
        else:
            print(f"No JD text retrieved for {target}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    main()