"""Round 22: Malay first-turn listings, one follow-up question, and title cleanup."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import _listing_line
from app.services.system_prompts import detect_customer_language
from tests import test_qa_rerun_regressions as _qa

QA_MALAY = "Untuk kegunaan keluarga, tanam durian hujung minggu"
LISTINGS = [
    {
        "id": "tras-durian",
        "title": "9.7 ac Bentong Jln Tras Durian Land For Sale",
        "city": "Bentong",
        "acres": 9.7,
        "land_area_acres": 9.7,
        "property_type_sub": "Durian Land",
        "price": 3540500,
        "asking_price_myr": 3540500,
        "property_category": ["Agricultural"],
    },
    {
        "id": "batu5",
        "title": "Major Price Drop! 10 ac Bentong Batu 5 Durian Orchard For Sale",
        "city": "Bentong",
        "acres": 10,
        "land_area_acres": 10,
        "property_type_sub": "Durian Orchard",
        "price": 2000000,
        "asking_price_myr": 2000000,
        "property_category": ["Agricultural"],
    },
]


class Round22MalayListingTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_qa_malay_sentence_is_detected_without_a_stored_language(self):
        self.assertEqual(detect_customer_language(QA_MALAY), "ms")
        self.assertEqual(
            detect_customer_language("Looking for durian land in Bentong for weekend farming"),
            "en",
        )

    def test_fresh_malay_first_turn_lists_in_malay_and_asks_budget(self):
        report = self._run_live(
            # The quoted QA sentence names no town. Bentong is added so the
            # listing search can run on this fresh first turn.
            [{"text": QA_MALAY + " di Bentong"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LISTINGS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("Berikut ialah hartanah yang sepadan", reply)
        self.assertIn("Berapakah bajet anda?", reply)
        self.assertNotIn("Here are matching listings", reply)
        self.assertNotIn("What is your budget?", reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1)
        self.assertNotIn("Major Price Drop!", reply)

    def test_malay_purpose_turn_keeps_malay_listings_and_one_question(self):
        report = self._run_live(
            [
                {"text": "Hi saya Ali"},
                {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
                {"text": QA_MALAY},
            ],
            intent="buyer_search",
            reply="STUB",
            search_results=LISTINGS,
        )
        reply = report["turns"][2].get("reply") or ""
        self.assertIn("Berikut ialah hartanah yang sepadan", reply)
        self.assertIn("Berapakah bajet anda?", reply)
        self.assertNotIn("Here are matching listings", reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1)

    def test_fresh_english_first_turn_stays_english(self):
        report = self._run_live(
            [{"text": "Looking for durian land in Bentong for weekend farming"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LISTINGS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("Here are matching listings", reply)
        self.assertIn("What is your budget?", reply)
        self.assertNotIn("Berikut ialah", reply)
        self.assertNotIn("Berapakah bajet anda?", reply)

    def test_zh_listing_turn_stays_chinese(self):
        report = self._run_live(
            [{"text": "我想在文冬买农业地，可以介绍一下吗？"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LISTINGS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("以下是符合的房产", reply)
        self.assertRegex(reply, r"预算|您")
        self.assertNotIn("Here are matching listings", reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1)

    def test_marketing_prefix_is_stripped_from_displayed_titles(self):
        from app.services.agent_logic import display_listing_title

        self.assertEqual(
            display_listing_title("Major Price Drop! 10 ac Bentong Batu 5 Durian Orchard For Sale"),
            "10 ac Bentong Batu 5 Durian Orchard For Sale",
        )
        self.assertEqual(display_listing_title("🔥 Hot Deal! Land in Raub!!!"), "Land in Raub!!!")
        self.assertEqual(display_listing_title("Newtown Bentong Shoplot"), "Newtown Bentong Shoplot")
        self.assertEqual(display_listing_title("New Launch Condo"), "New Launch Condo")
        self.assertEqual(display_listing_title("New! 5 ac Durian"), "5 ac Durian")
        self.assertEqual(display_listing_title("10 ac Durian Land (Freehold)"), "10 ac Durian Land (Freehold)")
        self.assertEqual(
            display_listing_title("Major Price Drop! 10 ac Bentong Batu 5 Durian Orchard For Sale"),
            "10 ac Bentong Batu 5 Durian Orchard For Sale",
        )
        self.assertEqual(display_listing_title("🔥 Hot Deal!! 3 ac"), "3 ac")
        line = _listing_line(LISTINGS[1], "en", "Bentong")
        self.assertNotIn("Major Price Drop!", line)
        self.assertIn("10 ac Bentong Batu 5 Durian Orchard For Sale", line)


if __name__ == "__main__":
    unittest.main()
