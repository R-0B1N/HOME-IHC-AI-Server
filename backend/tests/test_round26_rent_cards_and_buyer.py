"""Round 26: English rent budget, card follow-up, buyer search phrases."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_processor import (
    close_intake_reply,
    finalize_customer_reply,
    sanitize_customer_reply,
    suppress_repeated_questions,
)
from app.services.role_contract import category_evidence, hot_lead_qualified
from tests import test_qa_rerun_regressions as _qa

EN_TURN = "Any houses for rent in Bentong?"
EN_BAD = (
    "I can certainly help you find a residential house for rent in Bentong. "
    "What is your preferred monthly rental budget?"
)
LEASE = (
    "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
    "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
    "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
)
AGRI = [
    {
        "id": "commercial",
        "title": "Bentong Commercial Land For Sale",
        "city": "Bentong",
        "property_type_sub": "Commercial Land",
        "property_category": ["Commercial"],
        "price": 500000,
        "asking_price_myr": 500000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "acres": 2,
        "land_area_acres": 2,
    },
    {
        "id": "agri",
        "title": "Bentong Agricultural Land For Sale",
        "city": "Bentong",
        "property_type_sub": "Agricultural Land",
        "property_category": ["Agricultural"],
        "price": 700000,
        "asking_price_myr": 700000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "acres": 5,
        "land_area_acres": 5,
    },
    {
        "id": "durian",
        "title": "Bentong Durian Orchard For Sale",
        "city": "Bentong",
        "property_type_sub": "Durian Orchard",
        "property_category": ["Agricultural"],
        "price": 900000,
        "asking_price_myr": 900000,
        "listing_status": "For Sale",
        "status": "For Sale",
        "acres": 6,
        "land_area_acres": 6,
    },
]


class Round26Tests(unittest.TestCase):
    def _run_live(self, *args, **kwargs):
        return _qa.QaRerunRegressionTests()._run_live(*args, **kwargs)

    def _chain(self, turn, bad, intent="buyer_search"):
        from app.services.agent_logic import process_persona_state_machine

        session = {"collected_data": {}, "state": "INIT"}
        with patch("app.services.agent_logic.classify_turn_intent", return_value=intent), \
             patch("app.services.agent_logic.generate_conversational_response", return_value={
                 "response": bad, "intent": "general", "extracted_data": {},
             }), \
             patch("app.services.agent_logic.search_properties", return_value=[]), \
             patch("app.services.agent_logic.find_matching_property", return_value=None), \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"):
            result = process_persona_state_machine("+60000000926", turn, session, "", "QA")
        updated = result["updated_session"]
        reply = sanitize_customer_reply(result.get("response"), updated)
        reply = suppress_repeated_questions(reply, updated)
        reply = close_intake_reply(reply, updated, turn_text=turn)
        return finalize_customer_reply(reply, updated, turn_text=turn), updated

    def test_english_rent_budget_reply_is_replaced_on_the_send_chain(self):
        reply, session = self._chain(EN_TURN, EN_BAD)
        self.assertNotRegex(reply.lower(), r"budget|bajet|预算")
        self.assertIn("yourself", reply.lower())
        self.assertEqual(session.get("persona_locked"), "tenant")

        report = self._run_live([{"text": EN_TURN}], intent="buyer_search", reply=EN_BAD)
        live = report["turns"][0].get("reply") or ""
        self.assertNotRegex(live.lower(), r"budget|bajet|预算")
        self.assertIn("yourself", live.lower())

        from app.services.conversation_processor import tenant_budget_invariant

        blocked = tenant_budget_invariant(EN_BAD, session, EN_TURN)
        self.assertNotRegex(blocked.lower(), r"budget|bajet|预算")

    def test_business_card_turn_keeps_ack_and_asks_the_next_tenant_step(self):
        report = self._run_live(
            [
                {"text": LEASE},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious property consultant"},
            ],
            intent="buyer_search",
            reply="Thanks, I can see the business card. I have noted the contact details.",
        )
        first_card = report["turns"][1].get("reply") or ""
        second_card = report["turns"][2].get("reply") or ""
        self.assertIn("business card", first_card.lower())
        self.assertEqual(first_card.count("?") + first_card.count("？"), 1, first_card)
        self.assertIn("business card", second_card.lower())
        self.assertEqual(second_card.count("?") + second_card.count("？"), 1, second_card)

    def test_clear_search_phrases_lock_buyer_and_bare_availability_does_not(self):
        buyers = (
            "looking for durian land in Bentong",
            "Hi, I looking durian land Bentong",
            "Looking for durian land in Bentong for weekend farming",
        )
        bare = (
            "ada tanah durian di Raub?",
            "any land in Raub?",
            "is there durian land?",
        )
        for text in buyers:
            self.assertEqual(category_evidence(text), "buyer", text)
            report = self._run_live([{"text": text}], intent="buyer_search", reply="STUB")
            turn = report["turns"][0]
            self.assertIn("buyer", turn.get("labels") or [], text)
        for text in bare:
            self.assertIsNone(category_evidence(text), text)
            report = self._run_live([{"text": text}], intent="buyer_search", reply="STUB")
            turn = report["turns"][0]
            self.assertNotIn("buyer", turn.get("labels") or [], text)
            reply = (turn.get("reply") or "").lower()
            self.assertTrue("buy" in reply or "rent" in reply or "beli" in reply or "买" in reply, reply)
            self.assertNotIn("budget", reply)
            self.assertNotIn("matching listing", reply)

    def test_ambiguous_category_does_not_hand_over_on_town_type_and_budget(self):
        collected = {
            "location": "Bentong",
            "property_type": "Land",
            "buyer_budget": "RM800,000",
            "buyer_budget_grounded": True,
        }
        self.assertFalse(hot_lead_qualified("", collected, "Around RM 800k"))
        self.assertFalse(hot_lead_qualified("ambiguous", collected, "Around RM 800k"))
        report = self._run_live(
            [
                {"text": "any land in Raub?"},
                {"text": "Around RM 800k"},
            ],
            intent="buyer_search",
            reply="STUB",
        )
        self.assertFalse(report["turns"][1]["handover"]["fired"])
        self.assertNotIn("assigned agent will contact you", (report["turns"][1].get("reply") or "").lower())

    def test_filled_budget_is_not_asked_again(self):
        reply = finalize_customer_reply(
            "I have noted your enquiry.",
            {
                "language": "en",
                "persona_locked": "buyer",
                "reply_sentences_dropped": True,
                "collected_data": {
                    "customer_category": "buyer",
                    "location": "Bentong",
                    "property_type": "Land",
                    "buyer_budget": "RM800,000",
                    "budget": "RM800,000",
                    "buyer_budget_grounded": True,
                },
            },
            "any update?",
        )
        self.assertNotIn("budget", reply.lower(), reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1, reply)

    def test_agricultural_search_ranks_agri_ahead_of_commercial(self):
        report = self._run_live(
            [{"text": "我想在文冬买农业地，可以介绍一下吗？"}],
            intent="buyer_search",
            reply="STUB",
            search_results=AGRI,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("商业", reply)
        agri_at = min(index for index in (reply.find("农业"), reply.find("榴莲")) if index >= 0)
        self.assertGreaterEqual(agri_at, 0, reply)


if __name__ == "__main__":
    unittest.main()
