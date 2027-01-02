"""Round 25: choke-point tenant steps, photo turns, missing questions, town rank."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_processor import finalize_customer_reply
from app.services.role_contract import category_evidence
from tests import test_qa_rerun_regressions as _qa

RENTALS = [
    {
        "id": "mutiara",
        "title": "Taman Mutiara Height Semi-D For Rent in Bentong",
        "city": "Bentong",
        "property_type_sub": "Semi-D",
        "price": 1800,
        "asking_price_myr": 1800,
        "monthly_rental_income_myr": 1800,
        "listing_status": "For Rent",
        "status": "For Rent",
        "built_up_area_sqft": 1400,
    },
]

TOWNS = [
    {
        "id": "bt1",
        "title": "Bukit Tinggi Agro Land For Sale",
        "city": "Bukit Tinggi",
        "area": "Bukit Tinggi",
        "search_corpus_markdown": "Bentong district hillside",
        "price": 500000,
        "asking_price_myr": 500000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "property_type_sub": "Agricultural Land",
        "acres": 3,
        "land_area_acres": 3,
    },
    {
        "id": "bt2",
        "title": "Bukit Tinggi Hill Land For Sale",
        "city": "Bukit Tinggi",
        "area": "Bukit Tinggi",
        "search_corpus_markdown": "near Bentong",
        "price": 600000,
        "asking_price_myr": 600000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "property_type_sub": "Agricultural Land",
        "acres": 4,
        "land_area_acres": 4,
    },
    {
        "id": "bw",
        "title": "Bentong Durian Land For Sale",
        "city": "Bentong",
        "area": "Bentong",
        "price": 900000,
        "asking_price_myr": 900000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "property_type_sub": "Agricultural Land",
        "acres": 5,
        "land_area_acres": 5,
    },
]

LEASE = (
    "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
    "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
    "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
)


class Round25ChokePointTests(unittest.TestCase):
    def _run_live(self, *args, **kwargs):
        return _qa.QaRerunRegressionTests()._run_live(*args, **kwargs)

    def test_english_tenant_budget_stub_is_replaced_at_finalize(self):
        bad = "What is your preferred monthly budget for the rental?"
        turn = "Any houses for rent in Bentong?"
        locked = finalize_customer_reply(
            bad,
            {
                "language": "en",
                "persona_locked": "tenant",
                "collected_data": {
                    "customer_category": "tenant",
                    "location": "Bentong",
                    "property_type": "House",
                },
            },
            turn,
        )
        unlocked = finalize_customer_reply(bad, {"language": "en"}, turn)
        for reply in (locked, unlocked):
            self.assertIn("yourself", reply.lower())
            self.assertNotIn("budget", reply.lower())

        report = self._run_live(
            [{"text": turn}],
            intent="buyer_search",
            reply=bad,
            search_results=RENTALS,
        )
        live = report["turns"][0].get("reply") or ""
        self.assertIn("yourself", live.lower())
        self.assertNotIn("budget", live.lower())
        self.assertNotIn("RM", live)

    def test_malay_tenant_listing_and_bajet_stub_is_replaced(self):
        bad = "Berikut ialah hartanah yang sepadan: Taman Mutiara Height Semi-D, Bentong, RM1,800. Apakah bajet sewaan bulanan anda?"
        turn = "Ada rumah untuk disewa di Bentong?"
        reply = finalize_customer_reply(bad, {"language": "ms"}, turn)
        self.assertIn("diri sendiri", reply.lower())
        self.assertNotIn("bajet", reply.lower())
        self.assertNotIn("Mutiara", reply)
        self.assertNotIn("RM", reply)

        report = self._run_live(
            [{"text": turn}],
            intent="buyer_search",
            reply=bad,
            search_results=RENTALS,
        )
        live = report["turns"][0].get("reply") or ""
        self.assertIn("diri sendiri", live.lower())
        self.assertNotIn("bajet", live.lower())
        self.assertNotIn("Mutiara", live)

    def test_tenant_handover_fires_after_step_4(self):
        turns = [
            {"text": "Any houses for rent in Bentong?"},
            {"text": "For myself"},
            {"text": "Personal name"},
            {"text": "My name is QA Tenant"},
            {"text": "Malaysian"},
            {"text": "Engineer"},
            {"text": "Move in February"},
            {"text": "1 year"},
            {"text": "2 people"},
            {"text": "Budget RM1500 per month"},
            {"text": "Semi-D"},
            {"text": "Unfurnished"},
            {"text": "Own use"},
        ]
        report = self._run_live(
            turns,
            intent="tenant",
            reply="What is your preferred monthly budget for the rental?",
            search_results=RENTALS,
        )
        asked = [turn.get("reply") or "" for turn in report["turns"]]
        fired = [index for index, turn in enumerate(report["turns"], 1) if (turn.get("handover") or {}).get("fired")]
        self.assertNotIn("budget", asked[0].lower(), asked[0])
        budget_turn = next((index for index, reply in enumerate(asked, 1) if "budget" in reply.lower()), None)
        self.assertIsNotNone(budget_turn, asked)
        self.assertGreater(budget_turn, 1, asked)
        self.assertTrue(fired, asked)
        self.assertGreater(fired[0], budget_turn, (fired, asked))
        self.assertIn("own use", asked[fired[0] - 2].lower(), asked)

    def test_raub_label_follows_the_customers_own_words(self):
        buy = (
            "nak beli tanah durian di Raub",
            "mahu beli tanah durian di Raub",
            "membeli tanah durian di Raub",
            "tanah durian di Raub untuk dijual",
            "cari tanah durian di Raub, bajet RM500,000",
            "asking price for durian land in Raub",
        )
        bare = (
            "ada tanah durian di Raub?",
            "cari tanah durian di Raub",
        )
        for text in buy:
            self.assertEqual(category_evidence(text), "buyer", text)
            report = self._run_live([{"text": text}], intent="general", reply="STUB")
            turn = report["turns"][0]
            self.assertIn("buyer", turn.get("labels") or [], text)
            self.assertEqual((turn.get("lead_fields") or {}).get("category"), "buyer", text)
        for text in bare:
            self.assertIsNone(category_evidence(text), text)
            report = self._run_live([{"text": text}], intent="buyer_search", reply="STUB")
            turn = report["turns"][0]
            self.assertNotIn("buyer", turn.get("labels") or [], text)
            self.assertNotEqual((turn.get("lead_fields") or {}).get("category"), "buyer", text)

    def test_dropped_off_town_sentence_still_ends_with_one_question(self):
        report = self._run_live(
            [
                {"text": "Hi, looking for land in Bentong"},
                {"text": "Personal buyer"},
                {"role": "resolve", "text": ""},
                {"text": "Hi again, still interested in Bentong land"},
            ],
            intent="buyer_search",
            reply="I understand you are looking for agricultural land in the Bentong area. We also have a 10-acre orchard in Jerantut.",
        )
        reply = report["turns"][-1].get("reply") or ""
        self.assertNotIn("Jerantut", reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1, reply)

        session = {
            "language": "en",
            "persona_locked": "buyer",
            "reply_sentences_dropped": True,
            "collected_data": {
                "customer_category": "buyer",
                "location": "Bentong",
                "property_type": "Land",
            },
        }
        finalized = finalize_customer_reply(
            "I understand you are looking for agricultural land in the Bentong area.",
            session,
            "Hi again, still interested in Bentong land",
        )
        self.assertEqual(finalized.count("?") + finalized.count("？"), 1, finalized)

    def test_business_card_photo_turns_do_not_ask_utilities(self):
        report = self._run_live(
            [
                {"role": "customer", "text": LEASE},
                {"role": "customer", "text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
                {"role": "customer", "text": "", "images": 1, "vision_text": "Business card: fictitious property consultant"},
                {"role": "customer", "text": "", "images": 1, "vision_text": "Business card showing the staff number ending 4931"},
            ],
            intent="buyer_search",
            reply="Thanks, I can see the business card. I have noted the contact details.",
        )
        for turn in report["turns"][1:]:
            reply = turn.get("reply") or ""
            self.assertIn("business card", reply.lower(), reply)
            self.assertNotIn("utilities", reply.lower(), reply)
            self.assertNotIn("TNB", reply, reply)

        photo = finalize_customer_reply(
            "Which utilities do you need? For example TNB or solar electricity, or JBA water.",
            {
                "language": "en",
                "persona_locked": "tenant",
                "collected_data": {"customer_category": "tenant", "property_type": "Land", "location": "any"},
            },
            "[photo shows: Business card: fictitious lessee company]",
        )
        self.assertNotIn("utilities", photo.lower(), photo)
        self.assertIn("business card", photo.lower(), photo)

    def test_exact_town_ranks_ahead_of_district_mention(self):
        report = self._run_live(
            [{"text": "我想在文冬买农业地，可以介绍一下吗？"}],
            intent="buyer_search",
            reply="STUB",
            search_results=TOWNS,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertIn("文冬", reply)
        bentong_at = reply.find("文冬")
        bukit_at = reply.find("Bukit Tinggi")
        self.assertGreaterEqual(bentong_at, 0, reply)
        if bukit_at >= 0:
            self.assertLess(bentong_at, bukit_at, reply)

    def test_legacy_buyer_keeps_category_and_label_on_a_later_turn(self):
        from unittest.mock import patch

        from app.services.agent_logic import process_persona_state_machine

        session = {
            "introduced": True,
            "language": "en",
            "current_agent": "BUYER",
            "collected_data": {
                "introduced": True,
                "customer_category": "buyer",
                "location": "Bentong",
                "property_type": "Land",
            },
        }
        with patch("app.services.agent_logic.classify_turn_intent", return_value="general"), \
             patch("app.services.agent_logic.generate_conversational_response", return_value={
                 "response": "Thanks, I have noted that.",
                 "extracted_data": {},
             }), \
             patch("app.services.agent_logic.search_properties", return_value=[]), \
             patch("app.services.agent_logic.find_matching_property", return_value=None), \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"):
            result = process_persona_state_machine(
                phone_number="+60000000978",
                raw_text="ok",
                session=session,
                conversation_history="User: I want to buy land\nAssistant: Which area?",
                contact_name="Legacy",
            )
        updated = result["updated_session"]
        collected = updated.get("collected_data") or {}
        self.assertEqual(collected.get("customer_category"), "buyer")
        self.assertEqual(updated.get("persona_locked"), "buyer")
        self.assertEqual(str(updated.get("current_agent") or "").upper(), "BUYER")

        report = self._run_live(
            [{"text": "nak beli tanah di Bentong"}, {"text": "Bentong"}],
            intent="buyer_search",
            reply="Thanks, I have noted that.",
        )
        second = report["turns"][1]
        self.assertEqual((second.get("lead_fields") or {}).get("category"), "buyer")
        self.assertIn("buyer", second.get("labels") or [])

    def test_owner_valuation_and_for_sale_phrases_are_not_buyer(self):
        from app.services.role_contract import category_evidence

        for text in (
            "berapa harga tanah saya boleh dapat?",
            "harga pasaran rumah saya",
        ):
            self.assertNotEqual(category_evidence(text), "buyer", text)
        self.assertEqual(category_evidence("my land for sale"), "seller")
        self.assertEqual(category_evidence("tanah saya untuk dijual"), "seller")
        self.assertEqual(category_evidence("tanah durian di Raub untuk dijual"), "buyer")


if __name__ == "__main__":
    unittest.main()
