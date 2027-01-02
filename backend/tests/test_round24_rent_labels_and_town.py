"""Round 24: Malay rent intent, tenant step order, buyer labels, and town filter."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import _listing_line
from app.services.db_services import wanted_listing_transaction
from app.services.role_contract import category_evidence, hot_lead_qualified
from tests import test_qa_rerun_regressions as _qa

HOUSES = [
    {
        "id": "sale-house",
        "title": "Single Storey Terrace House For Sale in Bentong",
        "city": "Bentong",
        "acres": 0,
        "land_area_acres": 0,
        "built_up_area_sqft": 1200,
        "property_type_sub": "Terrace House",
        "price": 420000,
        "asking_price_myr": 420000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "rent-house",
        "title": "Single Storey Terrace House For Rent in Bentong",
        "city": "Bentong",
        "acres": 0,
        "land_area_acres": 0,
        "built_up_area_sqft": 1100,
        "property_type_sub": "Terrace House",
        "price": 1500,
        "asking_price_myr": 1500,
        "monthly_rental_income_myr": 1500,
        "listing_status": "For Rent",
        "status": "For Rent",
    },
]

LAND = [
    {
        "id": "jerantut",
        "title": "10-acre freehold durian orchard in Jerantut",
        "city": "Jerantut",
        "acres": 10,
        "land_area_acres": 10,
        "property_type_sub": "Durian Orchard",
        "price": 800000,
        "asking_price_myr": 800000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "bentong",
        "title": "9.7 ac Bentong Jln Tras Durian Land For Sale",
        "city": "Bentong",
        "acres": 9.7,
        "land_area_acres": 9.7,
        "property_type_sub": "Durian Land",
        "price": 3540500,
        "asking_price_myr": 3540500,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
    {
        "id": "karak",
        "title": "17 ac Karak Sg Dua MK Durian Land",
        "city": "Karak",
        "area": "Karak",
        "acres": 17,
        "land_area_acres": 17,
        "property_type_sub": "Durian Land",
        "price": 1200000,
        "asking_price_myr": 1200000,
        "listing_status": "For Sale",
        "status": "For Sale",
    },
]


class Round24RentLabelTownTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_malay_rent_question_is_tenant_and_not_a_sale_listing(self):
        self.assertEqual(category_evidence("Ada rumah untuk disewa di Bentong?"), "tenant")
        self.assertEqual(wanted_listing_transaction({"raw_text": "Ada rumah untuk disewa di Bentong?"}), "rent")
        report = self._run_live(
            [{"text": "Ada rumah untuk disewa di Bentong?"}],
            intent="buyer_search",
            reply="STUB",
            search_results=HOUSES,
        )
        turn = report["turns"][0]
        reply = turn.get("reply") or ""
        self.assertIn("tenant", turn.get("labels") or [])
        self.assertNotIn("buyer", turn.get("labels") or [])
        self.assertEqual((turn.get("lead_fields") or {}).get("category"), "tenant")
        self.assertNotIn("For Sale", reply)
        self.assertNotIn("RM420,000", reply)
        self.assertNotIn("bajet", reply.lower())
        self.assertNotIn("0 ekar", reply)

    def test_owner_and_tenant_rent_phrases(self):
        landlord = (
            "我有房子出租",
            "我的房子要出租",
            "我有一间店屋想租出去",
            "房子出租，月租1500",
            "rumah saya nak sewa",
            "saya ada rumah untuk disewa",
            "saya ada rumah nak sewa",
        )
        tenant = (
            "有房子出租吗",
            "我想租房",
            "有出租的房子吗",
            "Ada rumah untuk disewa di Bentong?",
            "saya nak sewa rumah",
            "月租多少？",
            "我想找月租1500以下的房子",
            "我有预算要租房",
            "我的朋友要租房",
        )
        for text in landlord:
            self.assertEqual(category_evidence(text), "landlord", text)
        for text in tenant:
            self.assertEqual(category_evidence(text), "tenant", text)

    def test_owner_rent_offer_stays_landlord(self):
        for text in (
            "nak sewakan rumah saya",
            "rumah saya untuk disewa",
            "rumah saya untuk disewakan",
            "saya punya rumah untuk disewakan",
        ):
            self.assertEqual(category_evidence(text), "landlord", text)

    def test_english_tenant_first_turn_asks_entity_before_budget(self):
        report = self._run_live(
            [{"text": "Any houses for rent in Bentong?"}],
            intent="tenant",
            reply="Here are matching listings: terrace house, Bentong, RM1,500. What is your budget?",
            search_results=HOUSES,
        )
        reply = (report["turns"][0].get("reply") or "").lower()
        self.assertIn("tenant", report["turns"][0].get("labels") or [])
        self.assertIn("yourself", reply)
        self.assertNotIn("budget", reply)
        self.assertNotIn("matching listings", reply)
        self.assertFalse(
            hot_lead_qualified(
                "tenant",
                {"location": "Bentong", "property_type": "House", "rent_budget": "RM1,500"},
                "Budget RM1,500",
            )
        )

    def test_malay_buyer_phrases_lock_buyer_on_the_label_path(self):
        phrases = (
            "nak beli tanah durian di Raub",
            "mahu beli tanah durian di Raub",
            "membeli tanah durian di Raub",
            "saya cari tanah durian di Raub, bajet RM500,000",
            "我想在劳勿购买榴莲地",
        )
        for text in phrases:
            self.assertEqual(category_evidence(text), "buyer", text)
            report = self._run_live(
                [{"text": text}],
                intent="general",
                reply="STUB",
                search_results=LAND,
            )
            turn = report["turns"][0]
            self.assertIn("buyer", turn.get("labels") or [], text)
            self.assertEqual((turn.get("lead_fields") or {}).get("category"), "buyer", text)

    def test_resume_turn_keeps_bentong_and_drops_jerantut(self):
        from app.services import agent_logic

        seen = []

        def fake_search(criteria, limit=10):
            seen.append(dict(criteria or {}))
            return list(LAND)

        report = self._run_live(
            [
                {"text": "Hi, looking for land in Bentong"},
                {"text": "Personal buyer"},
                {"role": "resolve", "text": ""},
                {"text": "Hi again, still interested in Bentong land"},
            ],
            intent="buyer_search",
            reply="We have a 10-acre freehold durian orchard in Jerantut. What is your budget?",
            search_results=LAND,
        )
        last = report["turns"][-1]
        reply = last.get("reply") or ""
        self.assertEqual((last.get("lead_fields") or {}).get("location"), "Bentong")
        self.assertNotIn("Jerantut", reply)
        self.assertNotIn("jerantut", reply.lower())

        session = {
            "introduced": True,
            "language": "en",
            "persona_locked": "buyer",
            "grounded_towns": ["Bentong"],
            "collected_data": {
                "introduced": True,
                "customer_category": "buyer",
                "location": "Bentong",
                "buyer_location": "Bentong",
                "property_type": "Land",
            },
        }
        with patch.object(agent_logic, "search_properties", side_effect=fake_search), \
             patch.object(agent_logic, "generate_conversational_response", return_value={
                 "response": "We have a 10-acre freehold durian orchard in Jerantut.",
                 "extracted_data": {},
             }):
            result = agent_logic.process_persona_state_machine(
                phone_number="+60000000924",
                raw_text="Hi again, still interested in Bentong land",
                session=session,
                conversation_history="User: looking for land in Bentong\nAssistant: What is your budget?",
                contact_name="Resume",
            )
        self.assertTrue(seen, "search was not called")
        self.assertTrue(all(str(item.get("location") or "") == "Bentong" for item in seen), seen)
        self.assertNotIn("Jerantut", result.get("response") or "")

    def test_listing_line_uses_listing_town_and_omits_zero_acres(self):
        house = _listing_line(HOUSES[0], "ms", "Bentong")
        self.assertNotIn("0 ekar", house)
        self.assertIn("1200", house.replace(",", ""))
        karak = _listing_line(LAND[2], "en", "Bentong")
        self.assertIn("Karak", karak)
        self.assertNotIn("Bentong", karak)
        self.assertNotIn("0 acres", _listing_line(HOUSES[0], "en", "Bentong"))


if __name__ == "__main__":
    unittest.main()
