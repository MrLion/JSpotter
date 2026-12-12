#!/usr/bin/env python3
"""Regression tests for the standardized pipeline tooling.

Run:
  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import journal  # noqa: E402
import search_adzuna as adzuna  # noqa: E402
import search_jobs  # noqa: E402
import validate_tailoring as vt  # noqa: E402
import verify_review as vr  # noqa: E402


class DedupeTests(unittest.TestCase):
    def _make_journal(self, path, rows):
        wb = Workbook()
        ws = wb.active
        self.assertIsNotNone(ws)
        ws.title = 'Jobs'
        for idx, (_, label, _) in enumerate(journal.JOBS_COLUMNS, 1):
            ws.cell(1, idx, label)
        for row_idx, values in enumerate(rows, 2):
            for key, value in values.items():
                ws.cell(row_idx, journal.JOBS_COL_INDEX[key], value)
        wb.save(path)

    def test_report_only_then_apply(self):
        rows = [
            {'company': 'Acme', 'title': 'PM A',
             'job_id': 'pm-a-at-acme-4482733783',
             'url': 'https://www.linkedin.com/jobs/view/pm-a-at-acme-4482733783',
             'match_score': 80, 'status': 'Not Applied'},
            {'company': 'Acme', 'title': 'PM B',
             'job_id': 'other-slug-at-acme-4482733783',
             'url': 'https://www.linkedin.com/jobs/view/other-slug-at-acme-4482733783',
             'match_score': None, 'status': 'Not Applied'},
            {'company': 'Acme', 'title': 'Different Role',
             'job_id': 'different-role-at-acme-4499999999',
             'url': 'https://www.linkedin.com/jobs/view/different-role-at-acme-4499999999',
             'match_score': 70, 'status': 'Not Applied'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path, rows)
            with contextlib.redirect_stdout(io.StringIO()):
                plan = journal.dedupe_jobs(path, apply=False)
            self.assertEqual(len(plan), 1)
            numeric_id, keeper, removals = plan[0]
            self.assertEqual(numeric_id, '4482733783')
            self.assertEqual((keeper['row'], [r['row'] for r in removals]), (2, [3]))
            self.assertEqual(load_workbook(path)['Jobs'].max_row, 4)  # report wrote nothing

            with contextlib.redirect_stdout(io.StringIO()):
                journal.dedupe_jobs(path, apply=True)
            wb = load_workbook(path)
            ws = wb['Jobs']
            self.assertEqual(ws.max_row, 3)
            ids = [ws.cell(r, journal.JOBS_COL_INDEX['job_id']).value for r in (2, 3)]
            self.assertIn('different-role-at-acme-4499999999', ids)
            self.assertEqual(len(list(Path(tmp).glob('journal_backup_*.xlsx'))), 1)

    def test_history_outranks_score_for_keeper(self):
        rows = [
            {'company': 'Acme', 'title': 'PM A', 'job_id': 'a-4482733783',
             'match_score': 90, 'status': 'Not Applied'},
            {'company': 'Acme', 'title': 'PM A alt', 'job_id': 'b-4482733783',
             'match_score': None, 'status': 'Applied'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path, rows)
            with contextlib.redirect_stdout(io.StringIO()):
                plan = journal.dedupe_jobs(path, apply=False)
            self.assertEqual(plan[0][1]['row'], 3)

    def test_no_numeric_id_is_not_a_duplicate(self):
        rows = [
            {'company': 'Acme', 'title': 'PM A', 'job_id': 'no-id-a', 'match_score': 80},
            {'company': 'Acme', 'title': 'PM B', 'job_id': 'no-id-b', 'match_score': 70},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path, rows)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(journal.dedupe_jobs(path, apply=False), [])

    def test_show_jobs_reads_without_writing(self):
        rows = [
            {'company': 'Acme', 'title': 'PM A', 'location': 'Boston, MA',
             'job_id': 'pm-a-4482733783', 'match_score': 80, 'ats_score': 90,
             'status': 'Not Applied'},
            {'company': 'Other', 'title': 'PM B', 'job_id': 'pm-b-4499999999',
             'match_score': 60, 'status': 'Not Applied'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path, rows)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                count = journal.show_jobs(path, company='Acme', job_id='pm-a-4482733783')
            self.assertEqual(count, 1)
            self.assertIn('PM A', buf.getvalue())
            self.assertNotIn('PM B', buf.getvalue())
            self.assertEqual(load_workbook(path)['Jobs'].max_row, 3)


class AdzunaJobIdTests(unittest.TestCase):
    def _make_journal(self, path):
        journal.init_journal(path)

    def test_mapper_uses_stable_adzuna_api_id(self):
        mapped = adzuna.map_job({
            'id': 5995319225,
            'title': 'Product Manager (AI)',
            'company': {'display_name': 'Acme'},
            'location': {'display_name': 'Boston, MA'},
            'redirect_url': 'https://www.adzuna.com/land/ad/5995319225?se=first&utm_medium=api',
        })
        self.assertEqual(mapped['job_id'], '5995319225')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path)
            with contextlib.redirect_stdout(io.StringIO()):
                journal.add_jobs([mapped], path)
            ws = load_workbook(path)['Jobs']
            self.assertEqual(ws.cell(2, journal.JOBS_COL_INDEX['job_id']).value, '5995319225')
            mapped['url'] = 'https://www.adzuna.com/land/ad/5995319225?se=second&utm_medium=api'
            with contextlib.redirect_stdout(io.StringIO()):
                added, skipped = journal.add_jobs([mapped], path)
            self.assertEqual((added, skipped), (0, 1))
            self.assertEqual(load_workbook(path)['Jobs'].max_row, 2)

    def test_url_fallback_strips_tracking_query(self):
        job = {
            'title': 'Product Manager, AI',
            'company': 'Acme',
            'location': 'Boston, MA',
            'url': 'https://www.adzuna.com/details/6000658785?utm_medium=api&utm_source=test',
            'match_score': 80,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            self._make_journal(path)
            with contextlib.redirect_stdout(io.StringIO()):
                journal.add_jobs([job], path)
            ws = load_workbook(path)['Jobs']
            self.assertEqual(ws.cell(2, journal.JOBS_COL_INDEX['job_id']).value, '6000658785')
            job['url'] = 'https://www.adzuna.com/details/6000658785?utm_medium=api&utm_source=other'
            with contextlib.redirect_stdout(io.StringIO()):
                added, skipped = journal.add_jobs([job], path)
            self.assertEqual((added, skipped), (0, 1))
            self.assertEqual(load_workbook(path)['Jobs'].max_row, 2)

    def test_manifest_tracks_only_rows_added_by_this_call(self):
        first = {
            'title': 'Product Manager, AI',
            'company': 'First Co',
            'location': 'Boston, MA',
            'url': 'https://www.adzuna.com/details/1111111111?utm_source=first',
            'job_id': '1111111111',
            'match_score': 80,
        }
        second = {
            'title': 'Senior Product Manager, AI',
            'company': 'Second Co',
            'location': 'Remote',
            'url': 'https://www.adzuna.com/details/2222222222?utm_source=second',
            'job_id': '2222222222',
            'match_score': 85,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.xlsx'
            manifest = Path(tmp) / 'last_add.json'
            self._make_journal(path)
            with contextlib.redirect_stdout(io.StringIO()):
                journal.add_jobs([first], path, manifest_path=manifest)
            data = json.loads(manifest.read_text())
            self.assertEqual(data['count'], 1)
            self.assertEqual(data['added'][0]['job_id'], '1111111111')

            with contextlib.redirect_stdout(io.StringIO()):
                journal.add_jobs([first, second], path, manifest_path=manifest)
            data = json.loads(manifest.read_text())
            self.assertEqual(data['count'], 1)
            self.assertEqual([r['job_id'] for r in data['added']], ['2222222222'])


class SearchJobsZeroResultTests(unittest.TestCase):
    @mock.patch("search_jobs.run_linkedin")
    @mock.patch("search_jobs.run_adzuna")
    def test_zero_results_from_both_sources_is_success(self, adzuna, linkedin):
        adzuna.return_value = ([], True, "")
        linkedin.return_value = ([], True, "")
        result = search_jobs.resolve_sources({}, "")
        self.assertTrue(result["ok"])
        self.assertEqual(result["jobs"], [])
        self.assertIn("no new jobs", result["reason"])

    @mock.patch("search_jobs.run_linkedin")
    @mock.patch("search_jobs.run_adzuna")
    def test_both_sources_error_is_failure(self, adzuna, linkedin):
        adzuna.return_value = ([], False, "api error")
        linkedin.return_value = ([], False, "timeout")
        result = search_jobs.resolve_sources({}, "")
        self.assertFalse(result["ok"])
        self.assertEqual(result["source"], "none")

    @mock.patch("search_jobs.run_linkedin")
    @mock.patch("search_jobs.run_adzuna")
    def test_one_working_source_with_zero_jobs_is_success(self, adzuna, linkedin):
        adzuna.return_value = ([], False, "api error")
        linkedin.return_value = ([], True, "")
        result = search_jobs.resolve_sources({}, "")
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "linkedin")
        self.assertIn("no new jobs", result["reason"])

    @mock.patch("search_jobs.run_linkedin")
    @mock.patch("search_jobs.run_adzuna")
    def test_adzuna_jobs_skip_linkedin_fallback(self, adzuna, linkedin):
        adzuna.return_value = ([{"title": "Product Manager"}], True, "")
        result = search_jobs.resolve_sources({}, "")
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "adzuna")
        linkedin.assert_not_called()

    @mock.patch("search_jobs._write_empty_result")
    @mock.patch("search_jobs.resolve_sources")
    @mock.patch("search_jobs.li.load_config")
    def test_main_zero_results_exits_normally(self, load_config, resolve, write_empty):
        load_config.return_value = {"search": {"keywords": "product manager"}}
        resolve.return_value = {"jobs": [], "source": "adzuna+linkedin", "raw": 0,
                                "ok": True, "reason": "no new jobs"}
        search_jobs.main()
        write_empty.assert_called_once_with(mock.ANY, "adzuna+linkedin", 0, "no new jobs")

    @mock.patch("search_jobs.run_linkedin")
    @mock.patch("search_jobs.run_adzuna")
    def test_zero_result_writes_empty_extract_and_ok_status(self, adzuna, linkedin):
        adzuna.return_value = ([], True, "")
        linkedin.return_value = ([], True, "")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with mock.patch.object(search_jobs.li, "OUTPUT_DIR", out), \
                 mock.patch.object(search_jobs.li, "STATUS_PATH", out / "search_status.json"), \
                 mock.patch.object(search_jobs.li, "load_config", return_value={
                     "search": {"keywords": "product manager", "max_results_per_search": 70}
                 }):
                search_jobs.main()
            self.assertEqual(json.loads((out / "linkedin_extract.json").read_text()), [])
            status = json.loads((out / "search_status.json").read_text())
            self.assertTrue(status["ok"])
            self.assertEqual(status["kept"], 0)
            self.assertIn("no new jobs", status["reason"])

    @mock.patch("search_jobs.li.write_status")
    @mock.patch("search_jobs.resolve_sources")
    @mock.patch("search_jobs.li.load_config")
    def test_main_source_failure_exits_nonzero(self, load_config, resolve, write_status):
        load_config.return_value = {"search": {"keywords": "product manager"}}
        reason = "both sources failed: Adzuna: api error; LinkedIn: timeout"
        resolve.return_value = {"jobs": [], "source": "none", "raw": 0,
                                "ok": False, "reason": reason}
        with self.assertRaises(SystemExit) as cm:
            search_jobs.main()
        self.assertEqual(cm.exception.code, 1)
        write_status.assert_called_once_with(False, reason, 0, 0, "none")


class VerbatimValidatorTests(unittest.TestCase):
    MASTER_BULLET = (
        'Led a cross-functional delivery team of engineers and designers to ship a '
        'platform used by customers across multiple international markets')

    def setUp(self):
        self._saved = vt.MASTER_BULLETS
        vt.MASTER_BULLETS = {vt._normalize_bullet(self.MASTER_BULLET)}

    def tearDown(self):
        vt.MASTER_BULLETS = self._saved

    def _entry(self, bullet, header='Product Manager — EPAM Systems (Sep 2020–May 2026)'):
        return {
            'url': 'https://example.test/job/1',
            'company': 'Acme',
            'title': 'Product Manager',
            'tailored_summary': 'One sentence summary.',
            'tailored_strengths': ['Product Strategy'],
            'tailored_highlights': [{'header': header, 'bullets': [bullet]}],
            'ats_keywords_injected': ['product strategy'],
            'highlights_changed_summary': 'test',
            'cover_letter': 'Dear Hiring Manager,\n\nFirst paragraph.\n\nSecond paragraph.\n\nSincerely,',
        }

    def test_master_bullet_passes(self):
        errors = vt.validate_entry(self._entry(self.MASTER_BULLET), 0)
        self.assertFalse(any('not verbatim' in e for e in errors), errors)

    def test_rewritten_bullet_is_rejected(self):
        errors = vt.validate_entry(
            self._entry('A rewritten bullet that is not the canonical master text ' + 'word ' * 30), 0)
        self.assertTrue(any('not verbatim' in e for e in errors), errors)

    def test_education_bullet_is_exempt(self):
        errors = vt.validate_entry(
            self._entry('Master of Science in Information Technology, Clark University',
                        header='Master of Science — Clark University (Jun 2019–Aug 2020)'), 0)
        self.assertFalse(any('not verbatim' in e for e in errors), errors)


class VerifyReviewTests(unittest.TestCase):
    def _valid(self):
        return {
            'company': 'Acme', 'title': 'Product Manager',
            'hr_score': 80, 'hm_score': 70, 'combined_score': 75.0,
            'threshold': 70, 'status': 'PASS',
            'hr_notes': 'HR note.', 'hm_notes': 'HM note.',
            'regenerate_feedback': '', 'status_note': '',
        }

    def test_valid_review(self):
        self.assertEqual(vr.verify_review(self._valid()), [])

    def test_list_notes_are_rejected(self):
        data = self._valid()
        data['hr_notes'] = ['a', 'b']
        self.assertTrue(any('single string' in e for e in vr.verify_review(data)))

    def test_combined_arithmetic_is_checked(self):
        data = self._valid()
        data['combined_score'] = 88
        self.assertTrue(any('combined_score' in e for e in vr.verify_review(data)))

    def test_status_must_match_threshold(self):
        data = self._valid()
        data['status'] = 'FAIL'
        self.assertTrue(any('contradicts' in e for e in vr.verify_review(data)))

    def test_breakdown_must_sum_to_score(self):
        data = self._valid()
        data['hr_breakdown'] = {'experience_bar': '16/20'}
        self.assertTrue(any('hr_breakdown' in e for e in vr.verify_review(data)))

    def test_dict_breakdown_scores_are_summed(self):
        data = self._valid()
        data['hr_breakdown'] = {
            'experience_bar': {'score': 40, 'max': 50, 'note': 'x'},
            'summary_scanability': {'score': 40, 'max': 50, 'note': 'y'},
        }
        self.assertEqual(vr.verify_review(data), [])

    def test_resolve_review_from_packet(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            reviews = tmp / 'reviews'
            reviews.mkdir()
            tailored = tmp / 'tailored'
            tailored.mkdir()
            old_reviews, old_tailored = vr.REVIEWS_DIR, vr.TAILORED_DIR
            vr.REVIEWS_DIR, vr.TAILORED_DIR = reviews, tailored
            try:
                packet = {'company': 'Acme Corp', 'title': 'Senior PM | AI'}
                packet_path = tmp / 'packet.json'
                packet_path.write_text(json.dumps(packet))
                review_path = reviews / 'Acme Corp_Senior PM  AI_review.json'
                review_path.write_text(json.dumps(self._valid()))
                resolved, errors = vr.resolve_review_path(packet_path)
                self.assertEqual(errors, [])
                self.assertEqual(resolved, review_path)
            finally:
                vr.REVIEWS_DIR, vr.TAILORED_DIR = old_reviews, old_tailored


if __name__ == '__main__':
    unittest.main()