#!/usr/bin/env python3
"""Verify a Gate-2 review JSON: schema, score arithmetic, and PASS/FAIL consistency.

The reviewer is an LLM, so its output is untrusted until this checks it. A review
that says PASS while its numbers say otherwise, or that stores hr_notes as a list
(which breaks the journal archiver), must not reach the application decision.

Usage:
  python3 verify_review.py output/tailoring_company.json
  python3 verify_review.py "resume/tailored/reviews/Company_Title_review.json"

When given a tailoring packet, the matching review JSON is resolved from
resume/tailored/reviews/ (then resume/tailored/). Exit 0 = valid, 1 = invalid.
"""

import argparse
import json
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).parent.parent
TAILORED_DIR = BASE_DIR / "resume" / "tailored"
REVIEWS_DIR = TAILORED_DIR / "reviews"

REQUIRED_FIELDS = ('company', 'title', 'hr_score', 'hm_score', 'combined_score',
                   'threshold', 'status')
STRING_FIELDS = ('hr_notes', 'hm_notes', 'regenerate_feedback', 'status_note')
LIST_FIELDS = ('hr_issues', 'hm_issues', 'hm_interview_questions')


def _safe(name):
    return "".join(c for c in str(name or '') if c.isalnum() or c in " -_").strip()


def _breakdown_total(breakdown):
    """Sum a breakdown of numbers or 'N/max' strings. None when unparseable."""
    total = 0.0
    for value in breakdown.values():
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            total += value
        elif isinstance(value, str):
            match = re.match(r'\s*(\d+(?:\.\d+)?)', value)
            if not match:
                return None
            total += float(match.group(1))
        elif isinstance(value, dict):
            score = value.get('score')
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                return None
            total += score
        else:
            return None
    return total


def verify_review(data):
    """Return a list of error strings for a parsed review JSON."""
    if not isinstance(data, dict):
        return ['review JSON must be an object']

    errors = []
    for field in REQUIRED_FIELDS:
        if field not in data:
            errors.append(f'missing required field "{field}"')

    scores = {}
    for field in ('hr_score', 'hm_score', 'combined_score', 'threshold'):
        value = data.get(field)
        if field not in data:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f'{field} must be a number')
        elif not 0 <= value <= 100:
            errors.append(f'{field} out of range: {value}')
        else:
            scores[field] = float(value)

    hr, hm = scores.get('hr_score'), scores.get('hm_score')
    combined, threshold = scores.get('combined_score'), scores.get('threshold')
    if hr is not None and hm is not None and combined is not None:
        expected = (hr + hm) / 2
        if abs(combined - expected) > 0.11:
            errors.append(
                f'combined_score {combined:g} != (hr_score {hr:g} + hm_score {hm:g}) / 2 = {expected:g}')
    if combined is not None and threshold is not None and 'status' in data:
        expected_status = 'PASS' if combined >= threshold else 'FAIL'
        if data.get('status') not in ('PASS', 'FAIL'):
            errors.append(f'status must be "PASS" or "FAIL", got {data.get("status")!r}')
        elif data['status'] != expected_status:
            errors.append(
                f'status {data["status"]} contradicts combined_score {combined:g} '
                f'vs threshold {threshold:g} (expected {expected_status})')

    for field in STRING_FIELDS:
        if field in data and not isinstance(data[field], str):
            errors.append(
                f'{field} must be a single string, not {type(data[field]).__name__} '
                f'(the journal archiver joins it and crashes on lists)')
    for field in LIST_FIELDS:
        if field in data and not isinstance(data[field], list):
            errors.append(f'{field} must be a list')

    for field, score_key in (('hr_breakdown', 'hr_score'), ('hm_breakdown', 'hm_score')):
        if field not in data:
            continue
        if not isinstance(data[field], dict):
            errors.append(f'{field} must be an object')
            continue
        total = _breakdown_total(data[field])
        if total is None:
            errors.append(f'{field} contains an unparseable score')
        elif score_key in scores and abs(total - scores[score_key]) > 0.11:
            errors.append(f'{field} sums to {total:g}, not {score_key} {scores[score_key]:g}')

    return errors


def resolve_review_path(arg):
    """Return (path, errors). Accepts a review JSON or the tailoring packet."""
    path = Path(arg)
    if not path.exists():
        return None, [f'file not found: {path}']
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        return None, [f'invalid JSON in {path}: {exc}']

    if isinstance(data, dict) and 'hr_score' in data:
        return path, []
    if not isinstance(data, dict):
        return None, [f'{path} is neither a review JSON nor a tailoring packet']

    company, title = data.get('company', ''), data.get('title', '')
    if not company:
        return None, [f'{path} has no company field to resolve its review']

    candidates = [
        REVIEWS_DIR / f'{_safe(company)}_{_safe(title)}_review.json',
        TAILORED_DIR / f'{_safe(company)}_review.json',
    ]
    found = [c for c in candidates if c.exists()]
    if not found:
        for directory in (REVIEWS_DIR, TAILORED_DIR):
            if directory.exists():
                found.extend(sorted(directory.glob(f'{_safe(company)}_review.json')))
                found.extend(sorted(directory.glob(f'{_safe(company)}_*_review.json')))
    found = list(dict.fromkeys(c for c in found if c.suffix == '.json'))
    if len(found) == 1:
        return found[0], []
    if not found:
        return None, [f'no review JSON found for {company} — {title}']
    return None, ['multiple review JSONs match; pass the exact file: ' +
                  ', '.join(str(c) for c in found)]


def main():
    parser = argparse.ArgumentParser(description='Verify a Gate-2 review JSON')
    parser.add_argument('path', help='review JSON, or a tailoring packet to resolve its review')
    args = parser.parse_args()

    review_path, errors = resolve_review_path(args.path)
    if errors or review_path is None:
        for error in errors:
            print(f'  ❌ {error}')
        return 1

    data = json.loads(review_path.read_text(encoding='utf-8'))
    errors = verify_review(data)
    if errors:
        print(f'INVALID: {review_path}')
        for error in errors:
            print(f'  ❌ {error}')
        return 1

    print(f'VERIFIED: {data["company"]} — {data["title"]}')
    print(f'  HR {data["hr_score"]:g} | HM {data["hm_score"]:g} | '
          f'combined {data["combined_score"]:g} (threshold {data["threshold"]:g}) | {data["status"]}')
    print(f'  file: {review_path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())