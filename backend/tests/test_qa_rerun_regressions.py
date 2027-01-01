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

    def _run_live(self, turns, *, intent="general", reply="Thanks, I have noted those details.", listing=None, extracted=None, search_results=None):
        from contextlib import contextmanager
        from unittest.mock import MagicMock, patch

        from app.services.conversation_simulator import MemoryRedis, run_scenario

        sessions = {}

        def get_session(phone):
            return sessions.setdefault(phone, {"collected_data": {}, "state": "INIT"})

        def save_session(phone, data):
            sessions[phone] = data

        @contextmanager
        def lock_session(phone, timeout=10):
            yield

        db = MagicMock()
        db.query.return_value.filter.return_value.limit.return_value.all.return_value = []
        db.query.return_value.filter.return_value.first.return_value = None
        db.query.return_value.all.return_value = []
        customer = MagicMock()
        customer.metadata_json = {}
        customer.id = "+60000000999"
        env = {"ENVIRONMENT": "staging", "SIMULATOR_ENABLED": "1", "STAGING_INBOX_ID": "4"}
        intent_fn = intent if callable(intent) else (lambda **_kwargs: intent)
        with patch.dict(os.environ, env, clear=False), \
             patch("app.services.conversation_simulator._session_factory", return_value=db), \
             patch("app.services.session_manager.SessionManager.get_session", side_effect=get_session), \
             patch("app.services.session_manager.SessionManager.save_session", side_effect=save_session), \
             patch("app.services.session_manager.SessionManager.lock_session", side_effect=lock_session), \
             patch("app.services.conversation_processor.SessionManager.get_session", side_effect=get_session), \
             patch("app.services.conversation_processor.SessionManager.save_session", side_effect=save_session), \
             patch("app.services.conversation_processor.SessionManager.lock_session", side_effect=lock_session), \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"), \
             patch("app.services.agent_logic.find_matching_property", return_value=listing), \
             patch("app.services.agent_logic.search_properties", return_value=list(search_results or ([listing] if listing else []))), \
             patch("app.services.agent_logic.generate_conversational_response", return_value={
                 "response": reply,
                 "intent": "general",
                 "extracted_data": extracted or {},
             }), \
             patch("app.services.conversation_processor.classify_turn_intent", side_effect=intent_fn), \
             patch("app.services.conversation_processor.extract_property_search_criteria", return_value={}), \
             patch("app.services.conversation_processor.search_properties", return_value=[]), \
             patch("app.services.conversation_processor.get_or_create_customer", return_value=customer), \
             patch("app.services.lead_handover.get_active_agents_and_employees", return_value=[]):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            return run_scenario({"name": "live", "turns": turns}, redis_client=MemoryRedis())

    def test_live_s04_landlord_survives_a_seller_intake_label(self):
        def intent(prompt="", **_kwargs):
            text = (prompt or "").lower()
            if "rent out" in text:
                return "seller_intake"
            if "commercial" in text or "asking rm" in text:
                return "seller_intake"
            return "general"

        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, I have a shoplot in Bentong I want to rent out"},
                {"role": "customer", "text": "Commercial, Bentong town"},
                {"role": "customer", "text": "QA Landlord"},
                {"role": "customer", "text": "Yes I am the registered owner"},
                {"role": "customer", "text": "1,600 sq ft ground floor, asking RM2,500 a month, available from February"},
            ],
            intent=intent,
        )
        self.assertEqual(report["turns"][1]["lead_fields"]["category"], "landlord")
        self.assertIn("landlord", report["turns"][1]["labels"])
        self.assertNotIn("buyer", report["turns"][1]["labels"])
        last = report["turns"][4]
        self.assertEqual(last["lead_fields"]["expected_rent"], "RM2,500")
        self.assertTrue(last["handover"]["fired"])
        self.assertNotIn("marketing", (last.get("reply") or "").lower())

    def test_live_s03_does_not_offer_a_wrong_town_viewing(self):
        listing = {
            "id": 7,
            "title": "Double storey end lot house at Taman Sagumpas, Temerloh",
            "city": "Temerloh",
            "price": 385000,
            "property_category": ["Residential"],
            "image_urls": [],
        }
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, looking for a house to rent in Bentong"},
                {"role": "customer", "text": "Residential, for my family"},
                {"role": "customer", "text": "For myself, personal name"},
                {"role": "customer", "text": "Name is QA Tenant, Malaysian, engineer"},
                {"role": "customer", "text": "Move in January, 1 year, 4 pax"},
                {"role": "customer", "text": "Budget RM1,500 per month"},
                {"role": "customer", "text": "Double storey house, partially furnished, for own use, moving in January"},
            ],
            intent="buyer_search",
            reply="The double storey end lot house at Taman Sagumpas, Temerloh. Would you like to schedule a viewing for this property?",
            listing=listing,
        )
        last = report["turns"][6]
        self.assertNotIn("schedule a viewing", (last.get("reply") or "").lower())
        self.assertNotIn("Temerloh", last.get("reply") or "")
        self.assertEqual(last["lead_fields"]["location"], "Bentong")
        self.assertIn("1,500", str(last["lead_fields"]["budget"]))
        self.assertNotIn("385", str(last["lead_fields"]["budget"]))
        background = report["turns"][3]["lead_fields"]["background"]
        self.assertEqual(background.get("nationality"), "Malaysian")
        self.assertEqual(background.get("occupation"), "engineer")
        self.assertTrue(last["handover"]["fired"])

    def test_live_s10_resolve_starts_a_fresh_conversation(self):
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, I want to talk to a real person please"},
                {"role": "customer", "text": "Hello?"},
                {"role": "resolve"},
                {"role": "customer", "text": "Hi, back again"},
            ],
            intent="general",
        )
        self.assertTrue(report["turns"][0]["handover"]["fired"])
        reply = report["turns"][3].get("reply") or ""
        self.assertNotIn("noted your message for our senior property specialist", reply.lower())

    def test_live_s08_sure_is_not_stored_as_a_location(self):
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, I'm a buyer"},
                {"role": "customer", "text": "Can I send you a photo?"},
                {"role": "customer", "text": "sure"},
            ],
            intent="general",
        )
        self.assertNotEqual(report["turns"][2]["lead_fields"].get("location"), "sure")
        self.assertIn("whenever you're ready", (report["turns"][2].get("reply") or "").lower())

    def test_live_s06_does_not_invent_kuantan_or_a_budget(self):
        text = (
            "Hi, good day. We are currently sourcing agricultural / plantation land. "
            "Location: Anywhere in Malaysia. Rental: Negotiable."
        )
        report = self._run_live(
            [{"role": "customer", "text": text}],
            intent="buyer_search",
            extracted={"location": "Kuantan", "buyer_location": "Kuantan", "budget": "RM 8,000,000", "buyer_budget": "RM 8,000,000"},
            listing={"id": 8, "title": "Kuantan land", "city": "Kuantan", "price": 8000000, "property_category": ["Land"], "image_urls": []},
        )
        fields = report["turns"][0]["lead_fields"]
        self.assertNotEqual(fields.get("location"), "Kuantan")
        self.assertNotIn("8,000,000", str(fields.get("budget") or ""))

    def test_live_s09_english_request_after_handover_is_answered_in_english(self):
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi saya Ali"},
                {"role": "customer", "text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
                {"role": "customer", "text": "Bajet dalam RM500 ribu"},
                {"role": "customer", "text": "Sorry, can we continue in English please?"},
            ],
            intent="buyer_search",
        )
        self.assertTrue(report["turns"][2]["handover"]["fired"])
        reply = report["turns"][3].get("reply") or ""
        self.assertIn("English", reply)
        self.assertIn("assigned agent will contact you", reply.lower())

    def test_live_handover_reply_hides_the_assignee_and_asks_nothing(self):
        seller = self._run_live(
            [
                {"role": "customer", "text": "Hi saya QA"},
                {"role": "customer", "text": "Can help to selle my father's house at bentong ?"},
                {"role": "customer", "text": (
                    "Location: No 1, Lorong QA. Taman Bentong Makmur. Bentong, Pahang.\n\n"
                    "Property type: Double storey house.\n\nLand size:\n\nBuilt-up size: -\n\n"
                    "Bedrooms: 4 rooms, 2 storerooms.\n\nBathrooms: 4 bathrooms.\n\n"
                    "Selling price: Estimated RM600,000 (open to market valuation)."
                )},
            ],
            intent="seller_intake",
            reply="Could you please provide the land size and the type of land title for this house?",
        )
        handover_reply = seller["turns"][2].get("reply") or ""
        self.assertTrue(seller["turns"][2]["handover"]["fired"])
        self.assertEqual(handover_reply, "The assigned agent will contact you as soon as possible.")
        self.assertNotIn("land size", handover_reply.lower())

        tenant = self._run_live(
            [
                {"role": "customer", "text": "Hi, looking for a house to rent in Bentong"},
                {"role": "customer", "text": "Residential, for my family"},
                {"role": "customer", "text": "For myself, personal name"},
                {"role": "customer", "text": "Name is QA Tenant, Malaysian, engineer"},
                {"role": "customer", "text": "Move in January, 1 year, 4 pax"},
                {"role": "customer", "text": "Budget RM1,500 per month"},
                {"role": "customer", "text": "Double storey house, partially furnished, for own use, moving in January"},
            ],
            intent="buyer_search",
        )
        last = tenant["turns"][6]
        reply = last.get("reply") or ""
        self.assertTrue(last["handover"]["fired"])
        self.assertEqual(reply.lower().count("assigned agent will contact you"), 1)
        assignee = str(last["handover"].get("assignee") or "")
        if assignee:
            self.assertNotIn(assignee.lower(), reply.lower())
        self.assertNotRegex(reply, r"\d{4,}")
        background = tenant["turns"][2]["lead_fields"].get("background") or {}
        self.assertNotEqual(background.get("employer"), "For myself, personal name")
        self.assertEqual(tenant["turns"][2]["lead_fields"].get("entity"), "For myself, personal name")

    def test_live_s09_ribu_budget_is_stored_in_full(self):
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi saya Ali"},
                {"role": "customer", "text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
                {"role": "customer", "text": "Bajet dalam RM500 ribu"},
            ],
            intent="buyer_search",
        )
        self.assertEqual(report["turns"][2]["lead_fields"]["budget"], "RM500,000")

    def test_live_s08_photo_offer_is_accepted_without_another_question(self):
        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, I'm a buyer"},
                {"role": "customer", "text": "Can I send you a photo?"},
            ],
            intent="general",
        )
        reply = report["turns"][1].get("reply") or ""
        self.assertIn("please send the photo", reply.lower())
        self.assertNotIn("?", reply)

    def test_live_s04_asks_expected_rent_then_hands_over_with_the_signed_line(self):
        def intent(prompt="", **_kwargs):
            text = (prompt or "").lower()
            if "rent out" in text or "commercial" in text or "asking rm" in text or "registered owner" in text:
                return "seller_intake"
            return "general"

        report = self._run_live(
            [
                {"role": "customer", "text": "Hi, I have a shoplot in Bentong I want to rent out"},
                {"role": "customer", "text": "Commercial, Bentong town"},
                {"role": "customer", "text": "QA Landlord"},
                {"role": "customer", "text": "Yes I am the registered owner"},
                {"role": "customer", "text": "1,600 sq ft ground floor, asking RM2,500 a month, available from February"},
            ],
            intent=intent,
            reply="Would you like to discuss the current market rental rates or potential sale trends?",
        )
        rent_asks = [
            turn.get("reply") or ""
            for turn in report["turns"]
            if "rent do you expect" in (turn.get("reply") or "").lower()
        ]
        self.assertLessEqual(len(rent_asks), 2)
        rent_indexes = [
            index for index, turn in enumerate(report["turns"])
            if "rent do you expect" in (turn.get("reply") or "").lower()
        ]
        for left, right in zip(rent_indexes, rent_indexes[1:]):
            self.assertGreater(right - left, 1)
        self.assertNotIn("sale trends", (report["turns"][3].get("reply") or "").lower())
        last = report["turns"][4]
        self.assertTrue(last["handover"]["fired"])
        self.assertEqual(last.get("reply"), "The assigned agent will contact you as soon as possible.")
        self.assertNotIn("potential tenants", (last.get("reply") or "").lower())

    def test_live_s06_anywhere_is_any_and_category_stays_tenant(self):
        text = (
            "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
            "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
            "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
        )
        report = self._run_live(
            [
                {"role": "customer", "text": text},
                {"role": "customer", "text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
            ],
            intent="buyer_search",
        )
        self.assertEqual(report["turns"][0]["lead_fields"]["location"], "any")
        self.assertEqual(report["turns"][1]["lead_fields"]["category"], "tenant")
        self.assertIn("tenant", report["turns"][1]["labels"])

    def test_live_post_handover_simple_and_complicated_questions(self):
        cases = [
            ("en", "Hi, I want to talk to a real person please", "What are your office hours?", "Monday to Friday", "Can you negotiate the price?"),
            ("ms", "Hi, I want to talk to a real person please", "Pejabat buka pukul berapa?", "Isnin hingga Jumaat", "Boleh runding harga?"),
        ]
        for _lang, opener, simple, expect, complicated in cases:
            report = self._run_live(
                [
                    {"role": "customer", "text": opener},
                    {"role": "customer", "text": simple},
                    {"role": "customer", "text": complicated},
                ],
                intent="general",
            )
            self.assertTrue(report["turns"][0]["handover"]["fired"])
            simple_reply = report["turns"][1].get("reply") or ""
            hard_reply = report["turns"][2].get("reply") or ""
            self.assertIn(expect, simple_reply)
            self.assertNotIn("assigned agent", simple_reply.lower())
            self.assertEqual(hard_reply, "The assigned agent will contact you as soon as possible.")
            self.assertNotRegex(simple_reply + hard_reply, r"\d{4,}")

    def test_buyer_handover_still_needs_town_type_and_budget(self):
        # Pinned: Nick kept this rule on 1 Jan 2027. Do not hand over on budget alone.
        self.assertFalse(hot_lead_qualified("buyer", {"buyer_budget_grounded": True}, "Around RM 800k"))
        self.assertFalse(
            hot_lead_qualified(
                "buyer",
                {"location": "Bentong", "property_type": "Land"},
                "Saya nak beli tanah di Bentong",
            )
        )
        self.assertTrue(
            hot_lead_qualified(
                "buyer",
                {"location": "Bentong", "property_type": "Land", "buyer_budget_grounded": True},
                "Around RM 800k",
            )
        )

    def test_viewing_reply_does_not_confirm_a_slot(self):
        from app.services import agent_logic

        source = open(agent_logic.__file__, encoding="utf-8").read()
        self.assertNotIn("I have scheduled your onsite viewing", source)
        self.assertIn("The assigned agent will contact you as soon as possible.", source)

    def test_customer_templates_and_sanitizer_hide_staff(self):
        from app.services.canned_lines import load_canned_lines
        from app.services.conversation_processor import sanitize_customer_reply

        def walk(node, path=""):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield from walk(value, f"{path}.{key}" if path else key)
            elif isinstance(node, str):
                yield path, node

        for key, text in walk(load_canned_lines()):
            lowered = text.lower()
            self.assertNotIn("{assignee}", lowered, key)
            self.assertNotIn("{agent}", lowered, key)
            self.assertNotIn("{specialist", lowered, key)
            self.assertNotRegex(text, r"\d{8,}", key)
        leaked = sanitize_customer_reply(
            "We have noted your message for QA Staff. Call 011-0000 1111.",
            {"assigned_agent_name": "QA Staff", "assigned_agent_phone": "011-0000 1111"},
        )
        self.assertNotIn("QA Staff", leaked)
        self.assertNotIn("1111", leaked)

    def test_sanitizer_leaves_ordinary_replies_and_irene_alone(self):
        from app.services.conversation_processor import sanitize_customer_reply
        from app.services.system_prompts import get_multilingual_greeting

        greeting = get_multilingual_greeting("en", "SIMULATED S09")
        samples = [
            "I am interested in the latest listing.",
            "The asking price is RM 1,500,000.",
            greeting,
            "Good day! 😊 I'm Irene Leong, a Senior Property Agent from ERA Realtor representing Home IHC.",
        ]
        session = {"assigned_agent_name": "test", "assigned_agent_phone": ""}
        for sample in samples:
            self.assertEqual(sanitize_customer_reply(sample, session), sample)

        dirty = (
            "We have noted your message for Ahmad Faiz (+60 12-000 1111). "
            "The assigned agent will contact you as soon as possible."
        )
        cleaned = sanitize_customer_reply(
            dirty,
            {"assigned_agent_name": "Ahmad Faiz", "assigned_agent_phone": "+60120001111"},
        )
        self.assertNotIn("Ahmad Faiz", cleaned)
        self.assertNotIn("1111", cleaned)
        self.assertNotIn("for  (", cleaned)
        self.assertIn("The assigned agent will contact you as soon as possible.", cleaned)

    def test_live_s02_post_handover_does_not_greet_or_leak(self):
        report = self._run_live([
            {"text": "Hi saya QA"},
            {"text": "Can help to selle my father's house at bentong ?"},
            {"text": (
                "Location: No 1, Lorong QA. Taman Bentong Makmur. Bentong, Pahang.\n\n"
                "Property type: Double storey house.\n\nSelling price: Estimated RM600,000."
            )},
            {"text": "sq ft and tenure need to check the house document"},
            {"text": "okay thank you"},
        ], intent="seller_intake")
        turns = report["turns"]
        self.assertTrue(turns[2]["handover"]["fired"] or turns[1]["handover"]["fired"])
        for turn in turns[3:]:
            reply = turn.get("reply") or ""
            self.assertNotIn("Thank you for contacting Home IHC", reply)
            self.assertNotIn("noted your message for", reply.lower())
            self.assertNotRegex(reply, r"\d{4,}")
            self.assertNotIn("for  (", reply)
        from app.services.conversation_processor import sanitize_customer_reply

        zh = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
        ], intent="buyer_search")
        for turn in list(turns) + list(zh["turns"]):
            reply = turn.get("reply") or ""
            self.assertEqual(sanitize_customer_reply(reply, {}), reply)

    def test_live_s09_complicated_line_follows_the_canned_flag(self):
        turns = [
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
            {"text": "Bajet dalam RM500 ribu"},
            {"text": "Boleh kurangkan harga dan atur lawatan hari Sabtu?"},
        ]
        os.environ.pop("MULTILANG_CANNED_ENABLED", None)
        off = self._run_live(turns, intent="buyer_search")
        self.assertEqual(
            off["turns"][3]["reply"],
            "The assigned agent will contact you as soon as possible.",
        )
        with __import__("unittest.mock").mock.patch.dict(os.environ, {"MULTILANG_CANNED_ENABLED": "1"}):
            on_ms = self._run_live(turns, intent="buyer_search")
            on_zh = self._run_live([
                {"text": "你好"},
                {"text": "我想在文冬买农业地，可以介绍一下吗？"},
                {"text": "预算大约50万令吉"},
                {"text": "可以减价并安排星期六看房吗？"},
            ], intent="buyer_search")
        self.assertIn("Ejen yang ditugaskan", on_ms["turns"][3]["reply"])
        self.assertIn("负责的经纪", on_zh["turns"][3]["reply"])

    def test_live_s09_chinese_town_type_and_budget_hand_over(self):
        from app.services.role_contract import own_buyer_budget, stated_towns, stated_type

        self.assertEqual(stated_towns("我想在文冬买农业地"), ["Bentong"])
        self.assertEqual(stated_towns("加叻或Karak"), ["Karak"])
        self.assertEqual(stated_type("农业地"), "Land")
        self.assertEqual(stated_type("房子"), "House")
        self.assertEqual(stated_type("店"), "Shop")
        self.assertEqual(own_buyer_budget("预算大约五十万令吉"), "RM500,000")
        self.assertEqual(own_buyer_budget("预算大约50万令吉"), "RM500,000")
        self.assertEqual(own_buyer_budget("RM50万"), "RM500,000")
        report = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            {"text": "预算大约五十万令吉"},
        ], intent="buyer_search")
        turn = report["turns"][2]
        fields = turn["lead_fields"]
        self.assertTrue(fields.get("location"))
        self.assertEqual(fields.get("budget"), "RM500,000")
        self.assertTrue(turn["handover"]["fired"])

    def test_live_s04_owner_question_is_not_repeated(self):
        report = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
            {"text": "1,600 sq ft ground floor, asking RM2,500 a month, available from February"},
        ], intent="seller_intake")
        replies = [turn.get("reply") or "" for turn in report["turns"]]
        owner_asks = sum("property owner" in reply.lower() or "representing the owner" in reply.lower() for reply in replies)
        self.assertLessEqual(owner_asks, 2)
        self.assertNotIn("property owner", replies[2].lower())

    def test_live_s03_personal_tenant_skips_company_and_keeps_move_in(self):
        report = self._run_live([
            {"text": "Hi, looking for a house to rent in Bentong"},
            {"text": "Residential, for my family"},
            {"text": "For myself, personal name"},
            {"text": "Name is QA Tenant, Malaysian, engineer"},
            {"text": "Move in January, 1 year, 4 pax"},
        ], intent="tenant_search")
        turns = report["turns"]
        self.assertNotIn("company name", (turns[3].get("reply") or "").lower())
        background = turns[4]["lead_fields"].get("background") or {}
        self.assertNotEqual(background.get("employer"), "Move in January, 1 year, 4 pax")
        self.assertTrue(background.get("move_in"))
        self.assertTrue(background.get("pax"))

    def test_live_131026_alerts_and_sends_no_customer_reply(self):
        env = {
            "ENVIRONMENT": "staging",
            "ADMIN_ALERT_RECIPIENTS_OVERRIDE": "+60000000111",
            "ADMIN_ALERTS_DRY_RUN": "1",
        }
        with __import__("unittest.mock").mock.patch.dict(os.environ, env):
            report = self._run_live([
                {"text": "Hi, looking for a house to rent in Bentong"},
                {"role": "meta_error_131026", "text": ""},
            ], intent="tenant_search")
        turns = report["turns"]
        self.assertEqual(turns[1].get("reply") or "", "")
        alerts = [event for event in turns[1].get("events") or [] if isinstance(event, dict) and event.get("event") == "admin_alert"]
        self.assertTrue(alerts)
        self.assertTrue(all(str(item.get("recipient") or "").startswith("…") or "*" in str(item.get("recipient") or "") for item in alerts))
        self.assertNotIn("0000000111", str(turns[1]))
        routing = [event for event in turns[1].get("events") or [] if isinstance(event, dict) and event.get("event") == "alert_routing"]
        self.assertTrue(routing)
        self.assertTrue(routing[0].get("intended"))

    def test_live_s09_chinese_handover_sets_the_buyer_label(self):
        report = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            {"text": "预算大约五十万令吉"},
        ], intent="buyer_search")
        turn = report["turns"][2]
        self.assertTrue(turn["handover"]["fired"])
        self.assertIn("buyer", turn["labels"])

    def test_live_s08_photo_followup_does_not_repeat_or_qualify_after_handover(self):
        report = self._run_live([
            {"text": "Hi, I'm a buyer"},
            {"text": "Can I send you a photo?"},
            {"text": "sure"},
            {"text": "", "images": 1, "vision_text": "FOR SALE wooden board"},
            {"text": "Hi"},
        ], intent="buyer_search")
        turns = report["turns"]
        self.assertIn("please send the photo", (turns[1].get("reply") or "").lower())
        self.assertNotEqual((turns[2].get("reply") or "").strip(), (turns[1].get("reply") or "").strip())
        self.assertNotIn("please send the photo", (turns[2].get("reply") or "").lower())
        follow = turns[4].get("reply") or ""
        self.assertNotIn("?", follow)
        self.assertNotIn("location", follow.lower())
        self.assertTrue(
            "assigned agent will contact you" in follow.lower()
            or "office" in follow.lower()
        )

    def test_live_s04_rent_question_is_not_repeated_on_the_next_turn(self):
        report = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
            {"text": "1,600 sq ft ground floor, asking RM2,500 a month, available from February"},
        ], intent="seller_intake")
        replies = [(turn.get("reply") or "").lower() for turn in report["turns"]]
        rent_turns = [index for index, reply in enumerate(replies) if "rent do you expect" in reply]
        self.assertLessEqual(len(rent_turns), 2)
        for left, right in zip(rent_turns, rent_turns[1:]):
            self.assertGreater(right - left, 1)
        self.assertTrue(report["turns"][4]["handover"]["fired"])

    def test_simulator_makes_no_real_chatwoot_calls(self):
        def _blocked(*_args, **_kwargs):
            raise AssertionError("real HTTP call during simulator run")

        scenarios = [
            [{"text": "Hi, I want to buy land in Bentong"}, {"text": "Budget RM500,000"}],
            [
                {"text": "Hi, I'm a buyer"},
                {"text": "Can I send you a photo?"},
                {"text": "sure"},
            ],
            [
                {"text": "你好"},
                {"text": "我想在文冬买农业地，可以介绍一下吗？"},
                {"text": "预算大约五十万令吉"},
            ],
            [
                {"text": "Hi, looking for a house to rent in Bentong"},
                {"role": "meta_error_131026", "text": ""},
            ],
        ]
        with __import__("unittest.mock").mock.patch("requests.request", side_effect=_blocked), \
             __import__("unittest.mock").mock.patch("requests.get", side_effect=_blocked), \
             __import__("unittest.mock").mock.patch("requests.post", side_effect=_blocked), \
             __import__("unittest.mock").mock.patch("requests.put", side_effect=_blocked):
            for turns in scenarios:
                report = self._run_live(turns, intent="buyer_search")
                captured = []
                for turn in report["turns"]:
                    captured.extend(turn.get("events") or [])
                    if turn.get("reply"):
                        captured.append("reply")
                    captured.extend(turn.get("labels") or [])
                self.assertTrue(captured)

    def test_sim_agents_payload_includes_staging_fixture(self):
        from app.services.chatwoot import _sim_agents_payload

        agents = _sim_agents_payload()
        self.assertTrue(any(item.get("id") == 1 and item.get("name") == "test" for item in agents))

    def test_assignment_failed_alerts_fallback_recipients_once(self):
        from unittest.mock import MagicMock
        from app.services.lead_handover import LeadHandoverService, clear_admin_alert_dedupe

        clear_admin_alert_dedupe()
        sent = []
        service = LeadHandoverService(
            send_template_func=lambda **kwargs: sent.append(kwargs.get("to_phone")) or {"messages": [{"id": "ok"}]},
            send_private_note_func=lambda *_args, **_kwargs: {"id": 1},
            get_agent_id_func=lambda _email: None,
            assign_agent_func=lambda *_args, **_kwargs: False,
        )
        service.get_admin_recipients = lambda db=None, untagged_only=False: [
            {"phone": "+60000000001", "name": "Irene"},
            {"phone": "+60000000002", "name": "Admin"},
        ]
        agent = {"name": "test", "email": "test@example.com", "phone": "+60000000009"}
        first = service._alert_admins_no_specialist(
            conversation_id=8800001,
            reason="assignment_failed",
            score=4,
            db=None,
            customer_name="QA",
            customer_phone="+60000000003",
            intent="seller",
            location="Bentong",
            property_type="House",
            budget="",
            conversation_summary="assignment failed",
            cw_link="",
            inbox_id=4,
            template_phone_number_id="1",
        )
        second = service._alert_admins_no_specialist(
            conversation_id=8800001,
            reason="assignment_failed",
            score=4,
            db=None,
            customer_name="QA",
            customer_phone="+60000000003",
            intent="seller",
            location="Bentong",
            property_type="House",
            budget="",
            conversation_summary="assignment failed",
            cw_link="",
            inbox_id=4,
            template_phone_number_id="1",
            alert_already_sent=True,
            handover_active=True,
        )
        self.assertEqual(first.get("routing_reason"), "assignment_failed")
        self.assertTrue(first.get("admin_alert") or sent)
        self.assertTrue(second.get("alert_suppressed") or second.get("status") == "suppressed")
        del agent

    def test_live_round7_intake_regressions(self):
        s01 = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
            {"text": "From KL"},
            {"text": "No name card"},
            {"text": "Looking for durian land in Bentong for weekend farming"},
            {"text": "Around RM 800k"},
        ], intent="buyer_search", reply="We have a 9.7-acre durian land listing in Bentong.", listing={
            "id": 9, "title": "9.7 acre durian land in Bentong", "city": "Bentong",
            "price": 800000, "property_category": ["Agricultural"], "image_urls": [],
        })
        self.assertNotIn("property link", (s01["turns"][4].get("reply") or "").lower())
        self.assertIn("9.7", s01["turns"][5].get("reply") or "")
        s05 = self._run_live([
            {"text": "Hi, I'm an agent, my buyer is looking for land in Raub"},
            {"text": "Agricultural land, about 10 acres, budget RM1.5 mil, investment"},
            {"text": "QA Agent, from Test Realty, REN 00000"},
            {"text": "Company name"},
        ], intent="agent_inquiry")
        self.assertNotIn("agency name", (s05["turns"][3].get("reply") or "").lower())
        s07 = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
            {"role": "agent", "text": "Hi, this is Irene's colleague, I'll help you from here"},
            {"text": "any update?"},
        ], intent="buyer_search")
        self.assertNotIn("property link", (s07["turns"][3].get("reply") or "").lower())
        self.assertNotIn("?", s07["turns"][3].get("reply") or "")


if __name__ == "__main__":
    unittest.main()
