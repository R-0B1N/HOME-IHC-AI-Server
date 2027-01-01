"""Round 16 listing labels, Chinese towns, and agricultural lease inference."""

import os
import re
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import _listing_line
from tests import test_qa_rerun_regressions as _qa

MAPPED = (
    "Durian Orchard (Agricultural Land)",
    "Highland Agricultural Land",
    "Agricultural Land",
    "Development Land",
    "Residential Land",
    "Commercial Land",
    "Industrial Land",
    "Rubber land",
    "Terrace House",
    "Warehouse",
    "Factory",
    "Shop",
)


class ListingLocaleRound16Tests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_mapped_subtypes_have_no_english_in_ms_or_zh(self):
        for subtype in MAPPED:
            item = {
                "title": "Sample listing",
                "property_type_sub": subtype,
                "property_category": ["Agricultural"],
                "acres": 6.3,
                "price": 1200000,
            }
            for language in ("ms", "zh"):
                line = _listing_line(item, language, "Bentong")
                self.assertNotIn(subtype, line)
                if subtype == "Rubber land" and language == "ms":
                    self.assertIn("Tanah Getah", line)
                self.assertNotRegex(line, r"(?i)durian orchard|agricultural land|development land|highland|residential|commercial|industrial|rubber land|terrace house|warehouse|factory")
                self.assertIn("6.3", line)
                self.assertIn("RM1,200,000", line)

    def test_unmapped_subtype_falls_back_without_english(self):
        item = {
            "title": "Mystery Plot",
            "property_type_sub": "Mystery Plot XYZ",
            "property_category": ["Agricultural Land"],
            "acres": 4,
            "price": 500000,
        }
        ms = _listing_line(item, "ms", "Raub")
        zh = _listing_line(item, "zh", "Raub")
        self.assertNotIn("Mystery", ms)
        self.assertNotIn("Mystery", zh)
        self.assertNotIn("XYZ", ms)
        self.assertNotIn("XYZ", zh)
        self.assertIn("Tanah Pertanian", ms)
        self.assertIn("农业地", zh)

    def test_zh_listing_uses_wendong_for_bentong(self):
        item = {
            "title": "9 acre rubber land",
            "property_type_sub": "Rubber land",
            "acres": 9,
            "price": 900000,
        }
        line = _listing_line(item, "zh", "Bentong")
        self.assertIn("文冬", line)
        self.assertNotIn("Bentong", line)
        unsure = _listing_line(item, "zh", "Bukit Tinggi")
        self.assertIn("Bukit Tinggi", unsure)

    def test_s06_agricultural_lease_does_not_ask_industrial_or_commercial(self):
        report = self._run_live(
            [{"text": "Hi, good day. We are sourcing agricultural / plantation land for a serious long-term leasing requirement. Land category: Agricultural."}],
            intent="tenant_search",
            reply="STUB",
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("industrial or commercial", reply.lower())
        self.assertTrue("?" in reply or "？" in reply)


if __name__ == "__main__":
    unittest.main()
