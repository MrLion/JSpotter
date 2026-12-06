#!/usr/bin/env python3
"""
Resume Tailoring Validator — validates LLM-generated tailoring JSON before generating PDFs.

Checks:
1. First career entry is first highlight (no client projects as separate entries)
2. Career order validated from config.json
3. No sole proprietor / entrepreneur / agentic trading entries
4. Bullets ≤ 15 words
5. Strength labels ≤ 4 words
6. Summary ≤ 4 sentences
7. No client-name prefixes in bullets (client names from config)
8. No pandering phrases ("directly relevant to", "well-suited for")
9. Uses preferred name, not full legal name
10. Cover letter has 3-4 body paragraphs
11. All required fields present
12. Every non-education bullet is verbatim from resume/MASTER_PROFILE.md
    (skipped only when that file does not exist, e.g. a template checkout)

Usage:
  python3 validate_tailoring.py output/tailoring_results.json
"""

import json
import sys
import re
from pathlib import Path

BASE_DIR = Path(__file__).parent.parent

def load_candidate_config():
    config_path = BASE_DIR / "config.json"
    if config_path.exists():
        with open(config_path) as f:
            cfg = json.load(f)
        return cfg.get("candidate", {})
    return {}

_CANDIDATE = load_candidate_config()
CAREER_ORDER = _CANDIDATE.get("career_order", [])
CONFLATION_METRICS = _CANDIDATE.get("conflation_metrics", {})
CLIENT_KEYWORDS = _CANDIDATE.get("client_keywords", {})
ENGAGEMENT_CHRONOLOGY = _CANDIDATE.get("engagement_chronology", [])
CLIENT_NAMES = _CANDIDATE.get("client_names_in_profile", {})
# Optional: phrases that are verbatim JD grafts (not the candidate's own labels).
# Keep generic / empty-safe — only flags when populated.
JD_GRAFT_PHRASES = [p.lower() for p in _CANDIDATE.get("jd_graft_phrases", [])]
BAD_KEYWORDS = _CANDIDATE.get("bad_keywords", ["Sole Proprietor", "Entrepreneur", "Agentic Trading", "Agentic Systems"])
PANDERING = _CANDIDATE.get("pandering_phrases", ["directly relevant to", "well-suited for", "perfectly aligned", "ideal candidate"])

_client_names = list(_CANDIDATE.get("client_names_in_profile", {}).values())
_client_prefix_pattern = r'^(' + '|'.join(re.escape(n) for n in _client_names) + r')\s*[\-:]' if _client_names else r'$^'
CLIENT_PREFIX_RE = re.compile(_client_prefix_pattern, re.I)

REQUIRED_FIELDS = ['url', 'company', 'title', 'tailored_summary', 'tailored_strengths',
                   'tailored_highlights', 'ats_keywords_injected', 'highlights_changed_summary', 'cover_letter']


def _normalize_bullet(text):
    """Whitespace/typographic normalization for verbatim master-profile comparison."""
    for src, dst in (('’', "'"), ('‘', "'"), ('“', '"'), ('”', '"'),
                     ('–', '-'), ('—', '-'), ('−', '-')):
        text = text.replace(src, dst)
    return ' '.join(text.split()).strip()


def _load_master_bullets():
    """Bullet strings from the canonical master profile, normalized for comparison.

    Returns an empty set when resume/MASTER_PROFILE.md is absent so template
    checkouts can still run the other checks.
    """
    master_path = BASE_DIR / 'resume' / 'MASTER_PROFILE.md'
    if not master_path.exists():
        return set()
    bullets = set()
    for line in master_path.read_text(encoding='utf-8').splitlines():
        stripped = line.strip()
        if stripped.startswith('- ') and len(stripped) > 40:
            bullets.add(_normalize_bullet(stripped[2:]))
    return bullets


MASTER_BULLETS = _load_master_bullets()


def validate_entry(entry, idx):
    errors = []
    company = entry.get('company', f'entry {idx}')
    
    # 1. Required fields
    for field in REQUIRED_FIELDS:
        if field not in entry or not entry[field]:
            errors.append(f'{company}: missing required field "{field}"')
    
    highlights = entry.get('tailored_highlights', [])
    
    # 2. First career entry must be first
    first_keywords = CAREER_ORDER[0].get("keywords", []) if CAREER_ORDER else []
    if highlights and first_keywords:
        first_header = highlights[0].get('header', '')
        if not any(kw in first_header for kw in first_keywords):
            errors.append(f'{company}: first career entry is not first highlight (got "{first_header}")')
    
    # 3. No bad entries
    for h in highlights:
        header = h.get('header', '')
        for kw in BAD_KEYWORDS:
            if kw in header:
                errors.append(f'{company}: bad entry found — "{header}"')
    
    # 4. Career order check (from config)
    headers = [h.get('header', '') for h in highlights]
    for i in range(len(CAREER_ORDER) - 1):
        entry_a = CAREER_ORDER[i]
        entry_b = CAREER_ORDER[i + 1]
        idx_a = next((j for j, h in enumerate(headers) if any(kw in h for kw in entry_a.get("keywords", []))), None)
        idx_b = next((j for j, h in enumerate(headers) if any(kw in h for kw in entry_b.get("keywords", []))), None)
        if idx_a is not None and idx_b is not None and idx_b < idx_a:
            errors.append(f'{company}: wrong career order — {entry_b.get("keywords", ["?"])[0]} (pos {idx_b}) before {entry_a.get("keywords", ["?"])[0]} (pos {idx_a})')
    
    # 5. No client-name prefixes in bullets
    for h in highlights:
        for b in h.get('bullets', []):
            if CLIENT_PREFIX_RE.match(b):
                errors.append(f'{company}: client-name prefix in bullet — "{b[:50]}"')

    # 5b. Conflation detection — using config-driven metrics
    for h in highlights:
        for b in h.get('bullets', []):
            bullet_lower = b.lower()
            for metric, valid_sources in CONFLATION_METRICS.items():
                if metric in bullet_lower:
                    mentioned_clients = []
                    for client, keywords in CLIENT_KEYWORDS.items():
                        for kw in keywords:
                            if kw in bullet_lower:
                                mentioned_clients.append(client)
                                break
                    for client in mentioned_clients:
                        if client not in valid_sources:
                            errors.append(f'{company}: possible metric conflation — "{metric}" belongs to {valid_sources} but bullet mentions "{client}"')

    # 5c. Engagement chronology within the EPAM block (Sep 2026).
    #     Engagement groups must appear most-recent-first and sit together,
    #     mirroring the master profile's reverse-chrono convention. The
    #     expected order comes from config.json -> candidate.engagement_chronology
    #     (generic script: no client names are hardcoded here).
    #     Only applies to the EPAM block — client engagements exist nowhere else.
    if ENGAGEMENT_CHRONOLOGY:
        rank = {c: i for i, c in enumerate(ENGAGEMENT_CHRONOLOGY)}

        def _client_of(text):
            t = text.lower()
            for client in ENGAGEMENT_CHRONOLOGY:
                for kw in CLIENT_KEYWORDS.get(client, []):
                    if kw in t:
                        return client
            return None

        for h in highlights:
            if 'epam' not in (h.get('header', '') or '').lower():
                continue
            seq = []  # (rank, client) in bullet order, deduped by consecutive group
            for b in h.get('bullets', []):
                c = _client_of(b)
                if c is None:
                    continue
                if not seq or seq[-1][1] != c:
                    seq.append((rank[c], c))
            # a) every group must be contiguous (no interleaving/reappearance)
            seen = set()
            prev = None
            for _, c in seq:
                if c != prev:
                    if c in seen:
                        errors.append(
                            f'{company}: engagement "{CLIENT_NAMES.get(c, c)}" appears in non-contiguous groups — '
                            f'keep each engagement\'s bullets together')
                    seen.add(c)
                    prev = c
            # b) groups must be ordered most-recent-first
            ranks = [r for r, _ in seq]
            if ranks != sorted(ranks):
                ordered = ' → '.join(CLIENT_NAMES.get(c, c) for _, c in seq)
                expected = ' → '.join(
                    CLIENT_NAMES.get(c, c) for c in sorted([x for _, x in seq], key=lambda x: rank[x]))
                errors.append(
                    f'{company}: EPAM engagement order not most-recent-first — got {ordered}; expected {expected}')
    
    # 5d. Numeric-integrity check — flag mangled/zero/empty dollar figures.
    #     Catches corruptions like "$30M" -> "0M" or "$M" (subagent edit dropping the value).
    #     NOTE: deliberately does NOT whitelist against conflation_metrics, which is
    #     engagement-scoped and not exhaustive — valid figures like $5M/$22M (Infinnity)
    #     and $2M (Sole IT) must not be flagged. Only structural corruption is caught.
    summary = entry.get('tailored_summary', '')
    body_text = summary + ' ' + ' '.join(
        b for h in highlights for b in h.get('bullets', [])
    )
    for m in re.finditer(r'\$0\b|\b0M\b|\$M\b|\$\s*0M\b', body_text, re.I):
        errors.append(f'{company}: numeric corruption — "{m.group(0)}" (zero/empty dollar figure)')

    # 5e. Career header dates must match config career_order canonical ranges.
    if CAREER_ORDER:
        # build map from any career keyword -> canonical dates
        canon = {}
        for c in CAREER_ORDER:
            for k in c.get("keywords", []):
                canon[k.lower()] = c.get("dates", "")
        for h in highlights:
            header = h.get('header', '')
            # normalize dashes/spaces to compare against canonical "(Sep 2020–May 2026)"
            norm = ' '.join(header.split()).replace('—','–').replace('-','–')
            for kw, dates in canon.items():
                if kw.lower() not in header.lower():
                    continue
                if not dates:
                    continue
                # strip the leading/trailing parens to search the span
                span = dates.strip('()')
                if span and span.lower() not in norm.lower():
                    errors.append(f'{company}: header dates "{header[-20:]}" do not match canonical "{dates}"')

    # 6. Bullets 25-35 words (formula: verb + product + scope + result + method)
    #    Education/bridge entries (e.g. "Master of Science ... Clark University") are exempt
    #    from the MINIMUM — rule 2b requires them to be ONE factual bullet.
    EDU_HEADER = ("master", "bachelor", "university", "degree", "certificate", "msc", "mba")
    for h in highlights:
        header_l = (h.get('header', '') or '').lower()
        is_edu = any(k in header_l for k in EDU_HEADER)
        for b in h.get('bullets', []):
            word_count = len(b.split())
            if word_count > 35:
                errors.append(f'{company}: bullet exceeds 35 words ({word_count}) — "{b[:40]}..."')
            elif word_count < 25 and not is_edu:
                errors.append(f'{company}: bullet under 25 words ({word_count}) — "{b[:40]}..."')

    # 6b. Verbatim-bullet audit — every non-education bullet must appear in the
    #     canonical master profile (whitespace/typographic normalized). The
    #     tailor selects and reorders; it never rewrites. Skipped only when
    #     MASTER_PROFILE.md is absent (template checkout).
    if MASTER_BULLETS:
        for h in highlights:
            header_l = (h.get('header', '') or '').lower()
            if any(k in header_l for k in EDU_HEADER):
                continue
            for b in h.get('bullets', []):
                if _normalize_bullet(b) not in MASTER_BULLETS:
                    errors.append(
                        f'{company}: bullet not verbatim from MASTER_PROFILE — "{b[:60]}..."')
    
    # 7. Strength labels ≤ 4 words
    for s in entry.get('tailored_strengths', []):
        word_count = len(s.split())
        if word_count > 4:
            errors.append(f'{company}: strength label exceeds 4 words ({word_count}) — "{s}"')
        if JD_GRAFT_PHRASES:
            sl = s.lower()
            for phrase in JD_GRAFT_PHRASES:
                if phrase in sl:
                    errors.append(f'{company}: strength uses JD-graft phrase — "{s}" (contains "{phrase}")')
    
    # 8. Summary ≤ 4 sentences (Sep 2026: user set 3-4; was ≤3)
    summary = entry.get('tailored_summary', '')
    sentence_count = summary.count('.') + summary.count('!') + summary.count('?')
    if sentence_count > 4:
        errors.append(f'{company}: summary exceeds 4 sentences ({sentence_count})')
    
    # 9. No pandering
    for phrase in PANDERING:
        if phrase.lower() in summary.lower() or phrase.lower() in entry.get('cover_letter', '').lower():
            errors.append(f'{company}: pandering phrase found — "{phrase}"')
    
    # 10. No full legal name
    all_text = summary + ' ' + entry.get('cover_letter', '')
    full_name = _CANDIDATE.get("full_name", "")
    if full_name and full_name.lower() in all_text.lower():
        errors.append(f'{company}: uses full legal name instead of preferred name')
    
    # 11. Cover letter paragraphs
    cover = entry.get('cover_letter', '')
    cover_normalized = cover.replace('\\n', '\n')
    paragraphs = [p for p in cover_normalized.split('\n\n') if p.strip()]
    if len(paragraphs) < 4 or len(paragraphs) > 7:
        errors.append(f'{company}: cover letter has {len(paragraphs)} paragraphs (expected 4-7 with greeting/signoff)')
    
    # 12. Dates on highlight headers
    for h in highlights:
        header = h.get('header', '')
        last_12 = header[-12:] if len(header) >= 12 else header
        if not any(c.isdigit() for c in last_12):
            errors.append(f'{company}: highlight header missing dates — "{header}"')
    
    # 13. Tools format — must be dict, not list
    tools = entry.get('tailored_tools')
    if tools is not None:
        if isinstance(tools, list):
            errors.append(f'{company}: tools returned as list (should be dict with category keys)')
        elif isinstance(tools, dict):
            for key, val in tools.items():
                if '**' in key or '**' in str(val):
                    errors.append(f'{company}: markdown asterisks in tools — "{key}"')
    
    # Semantic gate names live in generate_pdf.main (`_SEMANTIC_ERROR_MARKERS`), which is
    # the only place that decides PDF-or-no-PDF. This list is a local reminder, not logic.
    return errors


def validate_and_fix(entry):
    """Auto-fix fixable issues. Returns (fixed_entry, changes_made)."""
    changes = []
    highlights = entry.get('tailored_highlights', [])
    
    # Remove bad entries
    clean_highlights = [h for h in highlights if not any(kw in h.get('header', '') for kw in BAD_KEYWORDS)]
    if len(clean_highlights) < len(highlights):
        changes.append('removed sole proprietor/entrepreneur entries')
    
    # Reorder based on config career_order
    if CAREER_ORDER:
        ordered = []
        used = set()
        for career_entry in CAREER_ORDER:
            keywords = [kw.lower() for kw in career_entry.get("keywords", [])]
            for i, h in enumerate(clean_highlights):
                if i in used:
                    continue
                if any(kw in h.get('header', '').lower() for kw in keywords):
                    ordered.append(h)
                    used.add(i)
        # Append any remaining highlights
        other = [h for i, h in enumerate(clean_highlights) if i not in used]
        new_order = ordered + other
    else:
        new_order = clean_highlights
    
    if [h.get('header') for h in new_order] != [h.get('header') for h in clean_highlights]:
        changes.append('reordered highlights per config career_order')
    
    entry['tailored_highlights'] = new_order
    return entry, changes


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 validate_tailoring.py <tailoring_json> [--fix]")
        sys.exit(1)
    
    fix_mode = '--fix' in sys.argv
    filepath = sys.argv[1]
    
    with open(filepath) as f:
        data = json.load(f)
    
    if not isinstance(data, list):
        data = [data]
    
    all_errors = []
    fixed_count = 0
    
    for idx, entry in enumerate(data):
        errors = validate_entry(entry, idx)
        if errors:
            if fix_mode:
                entry, changes = validate_and_fix(entry)
                # Re-validate after fix
                remaining = validate_entry(entry, idx)
                if remaining:
                    all_errors.extend(remaining)
                if changes:
                    fixed_count += 1
                    print(f'  FIXED: {entry.get("company", "?")} — {", ".join(changes)}')
            else:
                all_errors.extend(errors)
    
    print(f'\n{"=" * 60}')
    if fix_mode:
        print(f'Fixed: {fixed_count} entries')
    print(f'Validation errors: {len(all_errors)}')
    
    if all_errors:
        print('\nErrors:')
        for e in all_errors:
            print(f'  ❌ {e}')
    
    if fix_mode and fixed_count > 0:
        with open(filepath, 'w') as f:
            json.dump(data, f, indent=2)
        print(f'\nSaved fixes to {filepath}')
    
    return len(all_errors)


if __name__ == '__main__':
    sys.exit(1 if main() > 0 else 0)