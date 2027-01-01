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

    def test_s03_personal_name_is_stored_before_the_next_question(self):
        from app.services.qualification_questions import qualification_turn, tenant_intake_complete

        session, collected = {}, {
            "customer_category": "tenant",
            "location": "Bentong",
            "property_type": "House",
            "name": "SIMULATED",
        }
        turns = [
            "Hi, looking for a house to rent in Bentong",
            "Residential, for my family",
            "For myself, personal name",
            "Name is QA Tenant, Malaysian, engineer",
            "Move in January, 1 year, 4 pax",
            "Budget RM1,500 per month",
            "Double storey house, partially furnished, for own use, moving in January",
        ]
        replies = []
        for text in turns:
            replies.append(qualification_turn(session, collected, None, "en", turn_text=text) or "")
        self.assertNotIn("enquiring for yourself", replies[2].lower())
        self.assertNotIn("company name", replies[2].lower())
        self.assertTrue(tenant_intake_complete(collected))
        self.assertTrue(session.get("qualification_done"))

    def test_s04_landlord_stays_landlord_and_rent_qualifies(self):
        from app.services.agent_logic import process_persona_state_machine

        session = {
            "current_agent": "LANDLORD",
            "collected_data": {
                "customer_category": "landlord",
                "location": "Bentong",
                "property_type": "Shop",
            },
        }
        with __import__("unittest.mock").mock.patch(
            "app.services.agent_logic.classify_turn_intent", return_value="buyer_search"
        ), __import__("unittest.mock").mock.patch(
            "app.services.agent_logic.generate_conversational_response",
            return_value={"response": "Would you like me to begin marketing this unit?", "intent": "buyer"},
        ), __import__("unittest.mock").mock.patch(
            "app.services.agent_logic.find_matching_property", return_value=None
        ), __import__("unittest.mock").mock.patch(
            "app.services.agent_logic.search_properties", return_value=[]
        ), __import__("unittest.mock").mock.patch(
            "app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"
        ):
            result = process_persona_state_machine(
                phone_number="+60000000222",
                raw_text="Commercial, Bentong town",
                session=session,
                conversation_history="Assistant: Hello",
                contact_name="SIMULATED landlord",
            )
        collected = result["updated_session"]["collected_data"]
        self.assertEqual(collected.get("customer_category"), "landlord")
        self.assertNotIn("marketing", (result.get("response") or "").lower())
        self.assertTrue(
            hot_lead_qualified(
                "landlord",
                {"location": "Bentong", "property_type": "Shop"},
                "1,600 sq ft ground floor, asking RM2,500 a month, available from February",
            )
        )

    def test_s06_business_card_vision_text_is_a_card(self):
        from app.services.llm import append_photo_description

        for text in (
            "Business card: fictitious lessee company, fictitious phone 03-0000 xxxx",
            "Business card: fictitious property consultant",
            "Business card showing the staff number ending 4931",
        ):
            self.assertEqual(classify_photo_text(text), "business_card")
            note = append_photo_description("", text)
            self.assertIn("business card", note.lower())
            self.assertNotIn("rental advertisement", note.lower())
            self.assertNotIn("asking about this advertisement", note.lower())

    def test_s09_budget_alone_is_not_a_buyer_handover(self):
        self.assertFalse(hot_lead_qualified("buyer", {}, "Bajet dalam RM500 ribu"))
        # S09 turn 3 fired the buyer rule: Bentong, land, and a budget were
        # already stored. The budget sentence alone does not qualify.
        self.assertTrue(
            hot_lead_qualified(
                "buyer",
                {
                    "location": "Bentong",
                    "property_type": "Land",
                    "buyer_budget_grounded": True,
                },
                "Bajet dalam RM500 ribu",
            )
        )

    def test_s08_signboard_does_not_flip_a_stated_buyer(self):
        from app.services.agent_logic import _record_sign_enquiry

        session = {"current_agent": "BUYER", "_category_before_turn": "buyer"}
        collected = {"customer_category": "buyer"}
        _record_sign_enquiry(
            session,
            collected,
            "[Photo shows: Yellow property signboard: FOR RENT, 出租, phone 011-0000 0000, BY: LEONG.]",
            ["img"],
            {},
        )
        self.assertEqual(collected.get("customer_category"), "buyer")

    def test_post_handover_question_uses_the_signed_line(self):
        from app.services.agent_logic import process_persona_state_machine

        session = {"handover_completed": True, "current_agent": "BUYER", "collected_data": {"customer_category": "buyer"}}
        result = process_persona_state_machine(
            phone_number="+60000000333",
            raw_text="Hello?",
            session=session,
            conversation_history="Assistant: The assigned agent will contact you as soon as possible.",
            contact_name="SIMULATED",
        )
        self.assertEqual(result.get("response"), "The assigned agent will contact you as soon as possible.")
        self.assertFalse(result.get("handover"))

    def test_listing_disambiguation_does_not_call_the_ad_a_shop(self):
        from app.services.system_prompts import get_multilingual_disambiguation_request

        text = get_multilingual_disambiguation_request("en", "SIMULATED")
        self.assertNotIn("shop", text.lower())
        self.assertIn("listing", text.lower())

    def test_cut_name_card_url_is_restored(self):
        from app.services import conversation_processor

        source = open(conversation_processor.__file__, encoding="utf-8").read()
        self.assertIn('startswith("mecard.my/")', source)

    def test_viewing_reply_does_not_confirm_a_slot(self):
        from app.services import agent_logic

        source = open(agent_logic.__file__, encoding="utf-8").read()
        self.assertNotIn("I have scheduled your onsite viewing", source)
        self.assertIn("The assigned agent will contact you as soon as possible.", source)


if __name__ == "__main__":
    unittest.main()
