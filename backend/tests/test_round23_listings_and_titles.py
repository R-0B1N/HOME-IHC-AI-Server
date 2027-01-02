"""Round 23: listing questions, exact title prefixes, sale/rent fit, and crop match."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import display_listing_title
from app.services.role_contract import category_evidence
from tests import test_qa_rerun_regressions as _qa

LONG_LISTINGS = [
    {
        "id": "chamang",
        "title": "Chamang Glade Residences – 2-Storey Semi-D for Sale in Bentong!",
        "city": "Bentong",
        "acres": 9.7,
        "land_area_acres": 9.7,
        "property_type_sub": "Durian Land",
        "price": 680000,
        "asking_price_myr": 680000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "temerloh",
        "title": "Below Market Value! Temerloh Jalan Selayang Durian Land For Sale",
        "city": "Bentong",
        "acres": 10,
        "land_area_acres": 10,
        "property_type_sub": "Durian Land",
        "price": 420000,
        "asking_price_myr": 420000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "tras",
        "title": "9.7 ac Bentong Jln Tras Durian Land For Sale Near Town With Water Source",
        "city": "Bentong",
        "acres": 9.7,
        "land_area_acres": 9.7,
        "property_type_sub": "Durian Land",
        "price": 3540500,
        "asking_price_myr": 3540500,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
]

RENT_AND_ZERO = LONG_LISTINGS + [
    {
        "id": "rent-zero",
        "title": "2 acres Freehold Durian Land for Rent in Bentong Main Town",
        "city": "Bentong",
        "acres": 2,
        "land_area_acres": 2,
        "property_type_sub": "Commercial Land",
        "price": 0,
        "asking_price_myr": 0,
        "monthly_rental_income_myr": 3000,
        "listing_status": "For Rent",
        "status": "For Rent",
    },
    {
        "id": "sale-zero",
        "title": "4 ac Bentong Durian Land For Sale",
        "city": "Bentong",
        "acres": 4,
        "land_area_acres": 4,
        "property_type_sub": "Durian Land",
        "price": 0,
        "asking_price_myr": 0,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
]

CROP_LISTINGS = [
    {
        "id": "palm",
        "title": "49 ac Raub Palm Oil Land For Sale",
        "city": "Raub",
        "acres": 49,
        "land_area_acres": 49,
        "property_type_sub": "Palm Oil Land",
        "price": 2000000,
        "asking_price_myr": 2000000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "durian",
        "title": "8 ac Raub Durian Land For Sale",
        "city": "Raub",
        "acres": 8,
        "land_area_acres": 8,
        "property_type_sub": "Durian Land",
        "price": 900000,
        "asking_price_myr": 900000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
]


def _ends_with_one_question(reply: str) -> None:
    text = (reply or "").strip()
    assert text.endswith("?") or text.endswith("？"), text
    assert text.count("?") + text.count("？") == 1, text


class Round23ListingAndTitleTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_english_listing_reply_ends_with_one_question(self):
        for text in (
            "Looking for durian land in Bentong for weekend farming",
            "Hi, I looking durian land Bentong",
        ):
            report = self._run_live(
                [{"text": text}],
                intent="buyer_search",
                reply="STUB",
                search_results=LONG_LISTINGS,
            )
            reply = report["turns"][0].get("reply") or ""
            self.assertIn("Here are matching listings", reply)
            _ends_with_one_question(reply)
            self.assertNotRegex(reply, r"RM[\d,]+\.\s*$")

    def test_no_match_listing_reply_ends_with_one_question(self):
        report = self._run_live(
            [{"text": "Looking for durian land in Bentong for weekend farming"}],
            intent="buyer_search",
            reply="STUB",
            search_results=[],
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("I do not have a matching listing in Bentong", reply)
        _ends_with_one_question(reply)

    def test_malay_and_chinese_listing_replies_end_with_one_question(self):
        malay = self._run_live(
            [{"text": "Untuk kegunaan keluarga, tanam durian hujung minggu di Bentong"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LONG_LISTINGS,
        )
        malay_reply = malay["turns"][0].get("reply") or ""
        self.assertIn("Berikut ialah hartanah yang sepadan", malay_reply)
        _ends_with_one_question(malay_reply)

        chinese = self._run_live(
            [{"text": "我想在文冬买榴莲地，可以介绍一下吗？"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LONG_LISTINGS,
        )
        chinese_reply = chinese["turns"][0].get("reply") or ""
        self.assertIn("以下是符合的房产", chinese_reply)
        _ends_with_one_question(chinese_reply)

    def test_listing_reply_uses_selector_when_qualification_is_complete(self):
        from app.services.conversation_processor import finalize_customer_reply

        session = {
            "language": "en",
            "collected_data": {
                "customer_category": "buyer",
                "location": "Bentong",
                "property_type": "Land",
                "buyer_property_type": "Land",
                "budget": "RM800,000",
                "buyer_budget": "RM800,000",
                "buyer_budget_grounded": True,
            },
        }
        reply = finalize_customer_reply(
            "Here are matching listings: 8 ac Raub Durian Land For Sale, 8 acres, Bentong, RM900,000.",
            session,
            turn_text="Looking for durian land in Bentong, budget RM800,000",
        )
        _ends_with_one_question(reply)
        self.assertRegex(reply.lower(), r"which listing|viewing|inspect")

    def test_title_allow_list_keeps_real_titles(self):
        self.assertEqual(
            display_listing_title("Below Market Value! Temerloh Jalan Selayang Durian Land For Sale"),
            "Temerloh Jalan Selayang Durian Land For Sale",
        )
        self.assertEqual(
            display_listing_title("Chamang Glade Residences – 2-Storey Semi-D for Sale in Bentong!"),
            "Chamang Glade Residences – 2-Storey Semi-D for Sale in Bentong!",
        )
        self.assertEqual(display_listing_title("Newtown Bentong Shoplot"), "Newtown Bentong Shoplot")
        self.assertEqual(display_listing_title("New Launch Condo"), "New Launch Condo")
        self.assertEqual(display_listing_title("10 ac Durian Land (Freehold)"), "10 ac Durian Land (Freehold)")
        self.assertEqual(display_listing_title("🔥 Hot Deal!! 3 ac"), "3 ac")
        self.assertEqual(
            display_listing_title("Major Price Drop! Below Market Value! 5 ac"),
            "5 ac",
        )
        self.assertEqual(display_listing_title("Hot Deal!"), "Hot Deal!")
        self.assertEqual(
            display_listing_title("🔥 Hot Deal! Land in Raub!!!"),
            "Land in Raub!!!",
        )

    def test_buyer_search_skips_rent_and_zero_price(self):
        report = self._run_live(
            [{"text": "Looking for durian land in Bentong for weekend farming"}],
            intent="buyer_search",
            reply="STUB",
            search_results=RENT_AND_ZERO,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("for Rent", reply)
        self.assertNotIn("RM0", reply)
        self.assertNotIn("4 ac Bentong Durian Land For Sale", reply)
        _ends_with_one_question(reply)

    def test_search_filter_matches_transaction_and_title_fallback(self):
        from app.services.db_services import filter_listings_for_enquiry

        kept = filter_listings_for_enquiry(
            RENT_AND_ZERO,
            {"transaction": "sale", "role": "buyer"},
        )
        titles = [item["title"] for item in kept]
        self.assertTrue(any("Durian Land For Sale" in title for title in titles))
        self.assertFalse(any("for Rent" in title for title in titles))
        self.assertFalse(any(item.get("price") in (0, None) for item in kept))

        rent_kept = filter_listings_for_enquiry(
            [
                {
                    "title": "Shop lot untuk disewa in Bentong",
                    "status": "Available",
                    "price": None,
                    "monthly_rental_income_myr": 2500,
                },
                {
                    "title": "Shop lot untuk dijual in Bentong",
                    "status": "Available",
                    "price": 800000,
                },
            ],
            {"transaction": "rent", "role": "tenant"},
        )
        self.assertEqual(len(rent_kept), 1)
        self.assertIn("disewa", rent_kept[0]["title"])

    def test_no_town_asks_for_area_and_does_not_invent_karak(self):
        report = self._run_live(
            [{"text": "Saya nak beli tanah durian"}],
            intent="buyer_search",
            reply="Berikut ialah hartanah yang sepadan: Tanah Durian, 5 ekar, di Karak, RM500,000.",
            search_results=CROP_LISTINGS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("Karak", reply)
        self.assertNotIn("Berikut ialah hartanah", reply)
        self.assertRegex(reply, r"Kawasan|kawasan|Bandar|bandar")
        self.assertEqual(reply.count("?") + reply.count("？"), 1)

    def test_durian_request_drops_palm_oil_when_durian_matches(self):
        report = self._run_live(
            [{"text": "nak beli tanah durian di Raub"}],
            intent="buyer_search",
            reply="STUB",
            search_results=CROP_LISTINGS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("Durian", reply)
        self.assertNotIn("Palm", reply)
        self.assertNotIn("49", reply)
        self.assertIn("buyer", report["turns"][0].get("labels") or [])

    def test_legacy_session_keeps_stored_bentong_without_grounded_towns(self):
        from unittest.mock import patch

        from app.services import agent_logic

        session = {
            "introduced": True,
            "language": "en",
            "persona_locked": "buyer",
            "collected_data": {
                "introduced": True,
                "customer_category": "buyer",
                "location": "Bentong",
                "buyer_location": "Bentong",
                "property_type": "Land",
                "buyer_property_type": "Land",
            },
        }
        self.assertNotIn("grounded_towns", session)
        seen = []

        def fake_search(criteria, limit=10):
            seen.append(dict(criteria or {}))
            return list(LONG_LISTINGS)

        with patch.object(agent_logic, "search_properties", side_effect=fake_search), \
             patch.object(agent_logic, "generate_conversational_response", return_value={
                 "response": "STUB",
                 "extracted_data": {},
             }):
            result = agent_logic.process_persona_state_machine(
                phone_number="+60000000923",
                raw_text="any durian land?",
                session=session,
                conversation_history="User: Looking for land in Bentong\nAssistant: Which type?",
                contact_name="Legacy",
            )
        collected = (result.get("updated_session") or session).get("collected_data") or {}
        self.assertEqual(collected.get("location"), "Bentong")
        self.assertEqual(collected.get("buyer_location"), "Bentong")
        self.assertTrue(any(str(item.get("location") or "") == "Bentong" for item in seen), seen)
        self.assertIn("Bentong", (result.get("updated_session") or session).get("grounded_towns") or [])

    def test_fresh_session_does_not_store_a_model_town_the_customer_never_said(self):
        report = self._run_live(
            [{"text": "Saya nak beli tanah durian"}],
            intent="buyer_search",
            reply="Berikut ialah hartanah yang sepadan: Tanah Durian, 5 ekar, di Karak, RM500,000.",
            extracted={"location": "Karak", "buyer_location": "Karak"},
            search_results=CROP_LISTINGS,
        )
        turn = report["turns"][0]
        reply = turn.get("reply") or ""
        self.assertNotIn("Karak", reply)
        self.assertRegex(reply, r"Kawasan|kawasan|Bandar|bandar")
        self.assertNotEqual((turn.get("lead_fields") or {}).get("location"), "Karak")

    def test_chinese_town_name_is_grounded(self):
        from app.services.role_contract import stated_towns

        self.assertEqual(stated_towns("我想在文冬买榴莲地"), ["Bentong"])
        self.assertEqual(stated_towns("加叻有榴莲地吗"), ["Karak"])
        report = self._run_live(
            [{"text": "我想在文冬买榴莲地，可以介绍一下吗？"}],
            intent="buyer_search",
            reply="STUB",
            search_results=LONG_LISTINGS,
        )
        turn = report["turns"][0]
        self.assertEqual((turn.get("lead_fields") or {}).get("location"), "Bentong")
        self.assertIn("以下是符合的房产", turn.get("reply") or "")

    def test_malay_beli_locks_buyer(self):
        self.assertEqual(category_evidence("beli tanah durian di Raub"), "buyer")
        self.assertEqual(category_evidence("nak beli tanah durian di Raub"), "buyer")
        report = self._run_live(
            [{"text": "beli tanah durian di Raub"}],
            intent="general",
            reply="STUB",
            search_results=CROP_LISTINGS,
        )
        turn = report["turns"][0]
        self.assertEqual((turn.get("lead_fields") or {}).get("category"), "buyer")
        self.assertIn("buyer", turn.get("labels") or [])


if __name__ == "__main__":
    unittest.main()
