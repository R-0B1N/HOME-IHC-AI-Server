"""Phase 0: pause, history labels, photo ack, seller phrases, and style."""

import asyncio
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import (
    _listing_specific_source,
    evaluate_captionless_photo_listing,
    process_persona_state_machine,
)
from app.services.human_takeover import (
    PAUSE_NOTE,
    handle_non_incoming_message,
    history_label,
    human_pause_active,
    is_human_outgoing,
    outgoing_is_bot,
)
from app.services.phase0_flags import human_pause_minutes
from app.services.photo_quality import (
    apply_style_contract,
    classify_photo_text,
    guard_unbacked_photo_promise,
)
from app.services.role_contract import (
    apply_role_evidence,
    is_explicit_seller_statement,
    own_asking_price,
)
from app.services.system_prompts import build_system_prompt, strip_vision_artifacts


class _Redis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
        return 1


def _human(content="Can you send a photo?", name="Staff"):
    return {
        "message_type": "outgoing",
        "private": False,
        "content": content,
        "conversation": {"id": 8800001},
        "sender": {"id": 42, "name": name, "type": "user", "email": "staff@example.com"},
    }


def _bot(content="Hello"):
    return {
        "message_type": "outgoing",
        "private": False,
        "content": content,
        "content_attributes": {"source": "ihc_backend"},
        "conversation": {"id": 8800001},
        "sender": {"id": 1, "name": "AI Agent", "type": "user"},
    }


class PauseTests(unittest.TestCase):
    def test_pause_minutes_default_is_120(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HUMAN_PAUSE_MINUTES", None)
            self.assertEqual(human_pause_minutes(), 120)

    def test_human_sets_pause_and_bot_does_not(self):
        redis = _Redis()
        human = handle_non_incoming_message(_human(), redis)
        self.assertEqual(human["status"], "human_pause_set")
        self.assertTrue(human_pause_active(redis, 8800001))
        redis2 = _Redis()
        bot = handle_non_incoming_message(_bot(), redis2)
        self.assertNotEqual(bot["status"], "human_pause_set")
        self.assertFalse(human_pause_active(redis2, 8800001))
        self.assertTrue(outgoing_is_bot(_bot()))
        self.assertFalse(is_human_outgoing(_bot()))

    def test_echo_without_sender_is_human(self):
        payload = {
            "message_type": "outgoing",
            "private": False,
            "content": "sent from the phone",
            "conversation": {"id": 8800002},
            "sender": None,
            "content_attributes": {},
        }
        self.assertTrue(is_human_outgoing(payload))

    def test_resume_private_note_clears_pause(self):
        from app.api.webhooks import chatwoot_webhook

        redis = _Redis()
        handle_non_incoming_message(_human(), redis)
        self.assertTrue(human_pause_active(redis, 8800001))
        payload = {
            "event": "message_created",
            "private": True,
            "content": "/resume",
            "message_type": "outgoing",
            "conversation": {"id": 8800001, "inbox_id": 4},
            "sender": {"id": 42, "name": "Staff", "type": "user"},
        }
        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps(payload).encode())
        request.headers = {}
        with patch("app.api.webhooks.redis_client", redis), patch(
            "app.services.chatwoot.send_private_note", return_value={"id": 1}
        ), patch.dict(os.environ, {"CHATWOOT_WEBHOOK_SECRET": ""}, clear=False):
            os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
            result = asyncio.run(chatwoot_webhook(request))
        self.assertEqual(result.get("command"), "/resume")
        self.assertFalse(human_pause_active(redis, 8800001))

    def test_status_resolve_clears_pause(self):
        from app.services.human_takeover import clear_pause_on_status

        redis = _Redis()
        handle_non_incoming_message(_human(), redis)
        clear_pause_on_status(
            {"event": "conversation_status_changed", "id": 8800001, "status": "resolved"},
            redis,
        )
        self.assertFalse(human_pause_active(redis, 8800001))


class HistoryTests(unittest.TestCase):
    def test_labels_human_and_bot_and_skips_activity(self):
        human = history_label(_human(name="Staff"))
        bot = history_label(_bot())
        activity = history_label({"message_type": "activity", "content": "added buyer", "sender": {}})
        self.assertEqual(human, "Agent (human, Staff)")
        self.assertEqual(bot, "Assistant")
        self.assertEqual(activity, "")

    def test_prompt_tells_the_model_not_to_contradict_staff(self):
        prompt = build_system_prompt(compact=True, conversation_history="Agent (human, Staff): Please wait.")
        self.assertIn("Agent (human)", prompt)
        self.assertIn("Do not contradict", prompt)


class PhotoAndSellerTests(unittest.TestCase):
    def test_photo_ack_is_removed_on_a_text_turn(self):
        canned = "Thanks for the photo! I'll check this unit with our team and update you here shortly."
        cleaned = guard_unbacked_photo_promise(
            canned, turn_has_image=False, handover_backed=False, language="en"
        )
        self.assertNotIn("Thanks for the photo", cleaned)
        self.assertNotIn("I'll check this unit", cleaned)

    def test_photo_ack_stays_when_the_image_turn_handed_over(self):
        from app.services.agent_logic import _SIGN_FOLLOWUP

        kept = guard_unbacked_photo_promise(
            _SIGN_FOLLOWUP["en"], turn_has_image=True, handover_backed=True, language="en"
        )
        self.assertEqual(kept, _SIGN_FOLLOWUP["en"])

    def test_listing_match_requires_the_title_or_address(self):
        prop = {"title": "Bentong Agricultural Land", "street_address": "Lot 9 Jalan Example"}
        self.assertEqual(_listing_specific_source(prop, "a phone and a name"), "")
        decision = evaluate_captionless_photo_listing(prop, {}, "a phone and a name")
        self.assertFalse(decision["accept"])
        self.assertEqual(decision["reason"], "not_specific")
        self.assertEqual(
            _listing_specific_source(prop, "please see Bentong Agricultural Land"),
            "title",
        )

    def test_business_card_does_not_arm_the_sign_flow_or_send_a_listing_image(self):
        card = (
            "[Customer sent a photo.] [Photo shows: Example Person. Director. "
            "person@example.com. Tel 012-000 0000. Example Sdn Bhd. "
            "The customer is asking about this advertisement, not offering their own property.] "
            "I want to lease about 300 acres of agricultural land for a plantation, 10 to 30 years."
        )
        self.assertEqual(classify_photo_text(card), "business_card")
        listing = {
            "id": "land-1",
            "title": "Bentong Agricultural Land",
            "image_urls": ["https://cdn.example/land.webp"],
            "status": "For Rent",
            "property_category": ["Agricultural"],
        }
        with patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"), patch(
            "app.services.agent_logic.generate_conversational_response",
            return_value={"response": "I can help with a long agricultural lease. Which district is the land in?", "intent": "buyer", "extracted_data": {}},
        ), patch("app.services.agent_logic.find_matching_property", return_value=listing), patch(
            "app.services.agent_logic.search_properties", return_value=[]
        ), patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"), patch(
            "app.services.agent_logic.resolve_sign_contact",
            return_value={"staff_hit": True, "phones": ["0120000000"], "listing": listing},
        ):
            result = process_persona_state_machine(
                phone_number="+600000000001",
                raw_text=card,
                session={},
                conversation_history="Assistant: Hello",
                images=["aGVsbG8="],
                contact_name="Synthetic Customer",
            )
        self.assertEqual(result["images_to_send"], [])
        self.assertNotIn("Thanks for the photo", result["response"])
        self.assertIn("lease", result["response"].lower())
        self.assertNotEqual(result.get("handover_reason"), "photo_no_match")

    def test_note_stripper_keeps_text_after_a_bracket_in_ocr(self):
        raw = (
            "[Photo shows: Board ] extra not offering their own property.] "
            "lease the land"
        )
        self.assertEqual(strip_vision_artifacts(raw), "lease the land")

    def test_seller_phrases_and_selling_price(self):
        self.assertTrue(is_explicit_seller_statement("Can help to selle my father's house at bentong?"))
        self.assertTrue(is_explicit_seller_statement("can help to sell the house"))
        self.assertTrue(is_explicit_seller_statement("sell the house"))
        self.assertFalse(is_explicit_seller_statement("is the house for sale?"))
        price = own_asking_price("Selling price: Estimated RM600,000")
        self.assertIsNotNone(price)
        self.assertIn("600", price)
        session = {}
        collected = {}
        assessment = apply_role_evidence(
            session,
            collected,
            "Can help to selle my father's house at bentong?",
        )
        self.assertEqual(assessment["role"], "seller")
        self.assertEqual(collected.get("customer_category"), "seller")
        self.assertEqual(session.get("current_agent"), "SELLER")

    def test_conv464_text_turn_does_not_keep_the_photo_line(self):
        with patch("app.services.agent_logic.classify_turn_intent", return_value="seller_intake"), patch(
            "app.services.agent_logic.generate_conversational_response",
            return_value={
                "response": "Thanks for the photo! I'll check this unit with our team and update you here shortly.",
                "intent": "seller",
                "extracted_data": {},
            },
        ), patch("app.services.agent_logic.find_matching_property", return_value=None), patch(
            "app.services.agent_logic.search_properties", return_value=[]
        ), patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"):
            result = process_persona_state_machine(
                phone_number="+600000000002",
                raw_text="sure",
                session={"collected_data": {"customer_category": "seller", "seller_evidence": "explicit"}, "current_agent": "SELLER", "seller_evidence": "explicit", "introduced": True},
                conversation_history="Assistant: Hello\nAgent (human, Staff): Can you send a photo?\nUser: sure",
                contact_name="Synthetic Customer",
            )
        self.assertNotIn("Thanks for the photo", result["response"])
        self.assertNotIn("I'll check this unit", result["response"])
        self.assertEqual(result["images_to_send"], [])


class StyleTests(unittest.TestCase):
    def test_strips_repeat_greeting_and_filler_and_caps_length(self):
        raw = (
            "Hi Aina! 😊 I have noted the house in Bentong. "
            "The next step is to confirm the land size. "
            "Please let me know if you need anything else. "
            "Would you like a second question? "
            "And a fourth sentence that should be dropped because it is extra."
        )
        cleaned = apply_style_contract(raw, first_contact=False)
        self.assertNotIn("Hi Aina", cleaned)
        self.assertNotIn("Please let me know", cleaned)
        self.assertLessEqual(cleaned.count("?") + cleaned.count("？"), 1)
        self.assertLessEqual(len([part for part in cleaned.split(".") if part.strip()]), 4)
        self.assertLessEqual(len(cleaned), 320)

    def test_first_reply_may_greet(self):
        raw = "Hi Aina! I can help you sell the house. Which area is it in?"
        cleaned = apply_style_contract(raw, first_contact=True)
        self.assertIn("Hi Aina", cleaned)

    def test_compact_prompt_has_the_style_limits(self):
        prompt = build_system_prompt(
            compact=True,
            customer_name="Aina",
            conversation_history="Assistant: Good day.",
        )
        self.assertIn("at most one question", prompt.lower())
        self.assertIn("Do not open with Hi", prompt)
        self.assertNotIn("Greet them naturally by name", prompt)
