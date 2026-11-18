"""Unit tests for backend/risk.py (no database, no LLM).

Run from backend/:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import risk  # noqa: E402


def _iso(offset_days: int) -> str:
    return (date.today() + timedelta(days=offset_days)).isoformat()


class NormalizeCityTests(unittest.TestCase):
    def test_casefold_and_whitespace(self):
        self.assertEqual(risk._normalize_city("  LISBON "), "lisbon")
        self.assertEqual(risk._normalize_city("New   York"), "new york")

    def test_strips_country_or_state_suffix(self):
        self.assertEqual(risk._normalize_city("Lisbon, Portugal"), "lisbon")
        self.assertEqual(risk._normalize_city("Austin, TX, USA"), "austin")
        self.assertEqual(risk._normalize_city("Paris , FR"), "paris")

    def test_plain_name_unchanged(self):
        self.assertEqual(risk._normalize_city("Tokyo"), "tokyo")

    def test_different_cities_stay_different(self):
        self.assertNotEqual(risk._normalize_city("Lisbon"), risk._normalize_city("Porto"))


class OverlapRuleTests(unittest.TestCase):
    def _assess(self, new_city, existing_city, new=(10, 15), existing=(12, 18)):
        items = [{"id": 1, "city": existing_city, "start_date": _iso(existing[0]), "end_date": _iso(existing[1])}]
        with mock.patch.object(risk, "list_itinerary_items", return_value=items):
            return risk.assess_itinerary_risk(new_city, _iso(new[0]), _iso(new[1]), user_id=1)

    def test_overlap_exact_same_spelling(self):
        res = self._assess("Lisbon", "Lisbon")
        self.assertEqual(res["level"], "medium")
        self.assertTrue(any("Overlaps an existing" in r for r in res["reasons"]))

    def test_overlap_lisbon_portugal_vs_lisbon(self):
        res = self._assess("Lisbon, Portugal", "Lisbon")
        self.assertEqual(res["level"], "medium")
        self.assertTrue(any("Overlaps an existing" in r for r in res["reasons"]))

    def test_overlap_reverse_direction(self):
        res = self._assess("Lisbon", "Lisbon, Portugal")
        self.assertTrue(any("Overlaps an existing" in r for r in res["reasons"]))

    def test_overlap_case_and_suffix_combined(self):
        res = self._assess("  LISBON, pt ", "lisbon")
        self.assertTrue(any("Overlaps an existing" in r for r in res["reasons"]))

    def test_no_overlap_different_city(self):
        res = self._assess("Porto, Portugal", "Lisbon")
        self.assertEqual(res, {"level": "low", "reasons": []})

    def test_no_overlap_same_city_disjoint_dates(self):
        res = self._assess("Lisbon, Portugal", "Lisbon", new=(10, 15), existing=(20, 25))
        self.assertEqual(res, {"level": "low", "reasons": []})

    def test_back_to_back_is_not_overlap(self):
        res = self._assess("Lisbon, Portugal", "Lisbon", new=(10, 15), existing=(15, 20))
        self.assertEqual(res, {"level": "low", "reasons": []})


if __name__ == "__main__":
    unittest.main()
