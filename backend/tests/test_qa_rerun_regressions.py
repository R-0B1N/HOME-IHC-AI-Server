"""Regressions from the 1 Jan staging simulator rerun. Synthetic text only."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.lead_handover import AgentSpecializationScorer
from app.services.photo_quality import apply_style_contract, classify_photo_text
from app.services.role_contract import (
    apply_role_evidence,
    hot_lead_qualified,
    is_explicit_renter,
    own_buyer_budget,
    own_landlord_rent,
)
from app.services.system_prompts import detect_customer_language, resolve_customer_language


class QaRerunRegressionTests(unittest.TestCase):
    def test_first_reply_keeps_the_greeting_name(self):
        reply = (
            "Hello SIMULATED S01-buyer 059! 😊 To check the exact details, "
            "could you share a screenshot?"
        )
        kept = apply_style_contract(reply, first_contact=True)
        self.assertTrue(kept.startswith("Hello SIMULATED"))
        from app.services import conversation_processor

        source = open(conversation_processor.__file__, encoding="utf-8").read()
        self.assertNotIn("first_contact=False", source)

    def test_buyer_budget_answer_and_landlord_monthly_rent(self):
        self.assertTrue(own_buyer_budget("Around RM 800k"))
        self.assertTrue(own_landlord_rent("asking RM2,500 a month"))
        self.assertTrue(
            hot_lead_qualified(
                "buyer",
                {"location": "Bentong", "property_type": "Land", "buyer_budget_grounded": True},
                "Around RM 800k",
            )
        )

    def test_rent_enquiry_and_sticky_landlord_and_agent(self):
        self.assertTrue(is_explicit_renter("Hi, looking for a house to rent in Bentong"))
        session = {"current_agent": "LANDLORD"}
        collected = {"customer_category": "landlord", "location": "Bentong", "property_type": "Shop"}
        apply_role_evidence(session, collected, "Commercial, Bentong town")
        self.assertEqual(collected["customer_category"], "landlord")
        session = {"current_agent": "AGENT"}
        collected = {"customer_category": "agent"}
        apply_role_evidence(session, collected, "Agricultural land, about 10 acres")
        self.assertEqual(collected["customer_category"], "agent")

    def test_house_counts_as_residential_for_the_bentong_specialist(self):
        location_hits, type_hits = AgentSpecializationScorer.score_parts(
            ["Bentong"],
            ["Residential"],
            "Bentong",
            "Double storey house",
            "sell my father's house at bentong",
        )
        self.assertGreaterEqual(location_hits, 1)
        self.assertGreaterEqual(type_hits, 1)

    def test_short_malay_greeting_stays_english_and_english_request_sticks(self):
        self.assertEqual(detect_customer_language("Hi saya Ali"), "en")
        self.assertEqual(detect_customer_language("Saya nak beli tanah di Bentong"), "ms")
        session = {"language": "zh"}
        self.assertEqual(
            resolve_customer_language(session, "Sorry, can we continue in English please?", "User: 你好"),
            "en",
        )
        self.assertEqual(resolve_customer_language(session, "For investment", "User: 你好"), "en")

    def test_business_card_text_is_not_a_sign(self):
        self.assertEqual(
            classify_photo_text("Example Person. Director. person@example.com. Tel 012-000 0000. Example Sdn Bhd."),
            "business_card",
        )

    def test_second_paused_turn_is_not_an_empty_queue(self):
        from unittest.mock import patch

        from app.services.conversation_simulator import MemoryRedis, run_scenario

        env = {
            "ENVIRONMENT": "staging",
            "SIMULATOR_ENABLED": "1",
            "STAGING_INBOX_ID": "4",
        }
        with patch.dict(os.environ, env, clear=False), \
             patch("app.api.webhooks.CHATWOOT_WEBHOOK_SECRET", None):
            report = run_scenario(
                {
                    "name": "pause",
                    "turns": [
                        {"role": "staff", "name": "Staff", "text": "I have this."},
                        {"role": "customer", "text": "Hello?"},
                        {"role": "customer", "text": "Still there?"},
                        {"role": "resolve"},
                        {"role": "customer", "text": "Hi again"},
                    ],
                },
                redis_client=MemoryRedis(),
            )
        self.assertEqual(report["turns"][1]["outcome"], "skipped_paused")
        self.assertNotEqual(report["turns"][2]["skip_reason"], "empty queue")
        self.assertNotEqual(report["turns"][4]["skip_reason"], "empty queue")

    def test_unassigned_handover_stays_marked_complete(self):
        from app.services.conversation_processor import ConversationQueueProcessor

        processor = ConversationQueueProcessor.__new__(ConversationQueueProcessor)
        session = {}
        initiated, _temp, _reply = processor.gate_public_handover(
            handover_initiated=True,
            assignment_verified=False,
            intent="seller",
            lead_temp="Hot",
            session=session,
            response_text="Thanks.",
            phone_number="+60000000001",
        )
        self.assertFalse(initiated)
        self.assertTrue(session.get("handover_completed"))

    def test_viewing_reply_does_not_confirm_a_slot(self):
        from app.services import agent_logic

        source = open(agent_logic.__file__, encoding="utf-8").read()
        self.assertNotIn("I have scheduled your onsite viewing", source)
        self.assertIn("The assigned agent will contact you as soon as possible.", source)


if __name__ == "__main__":
    unittest.main()
