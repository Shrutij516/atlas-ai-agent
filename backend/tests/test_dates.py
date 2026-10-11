"""Pins the documented date-normalization behavior of tools._normalize_date.

Run from backend/:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tools  # noqa: E402


class NormalizeDateTests(unittest.TestCase):
    def test_full_dates(self):
        self.assertEqual(tools._normalize_date("2027-05-05", "start_date"), "2027-05-05")
        self.assertEqual(tools._normalize_date("May 5, 2027", "start_date"), "2027-05-05")

    def test_feb_29_with_leap_year_is_accepted(self):
        self.assertEqual(tools._normalize_date("Feb 29, 2028", "start_date"), "2028-02-29")

    def test_feb_29_without_year_is_rejected_by_design(self):
        # Documented in README ("Date handling"): a year-less Feb 29 is rejected
        # and the user/model is asked for an explicit year.
        with self.assertRaises(ValueError) as ctx:
            tools._normalize_date("Feb 29", "start_date")
        self.assertIn("could not be parsed as a date", str(ctx.exception))

    def test_impossible_date_is_rejected(self):
        with self.assertRaises(ValueError):
            tools._normalize_date("2027-02-30", "start_date")


if __name__ == "__main__":
    unittest.main()
