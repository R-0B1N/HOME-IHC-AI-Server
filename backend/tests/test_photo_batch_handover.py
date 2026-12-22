"""Conv 330: a sign photo batched with questions must hand over and answer both."""

import datetime
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.agent_logic import (
    _PHOTO_ALREADY_WITH_TEAM,
    _SIGN_FOLLOWUP,
    _SIGN_PROMISE,
    _public_sign_reply,
    customer_sign_reply,
    is_low_signal_turn,
    process_persona_state_machine,
)
from app.services.conversation_processor import (
    ConversationQueueProcessor,
    build_photo_handover_note,
    cap_unmatched_sign_temperature,
    photo_admin_alert_skipped,
)
from app.services.db_services import extract_phone_candidates, note_phone_runs, resolve_sign_contact
from app.services.handover_assignee import handover_without_specialist, image_data_urls
from app.services.handover_lifecycle import (
    clear_photo_handover_state,
    handle_status_changed,
    reopened_handover_should_clear,
)
from app.services.lead_handover import (
    LeadHandoverService,
    admin_alert_recorded,
    clear_admin_alert_dedupe,
    remember_admin_alert,
)
from app.services.llm import append_photo_description
from app.services.role_contract import filter_unearned_followup, sanitize_unverified_reply
from app.services.system_prompts import (
    OWN_LISTING_PHONE_RULE,
    build_system_prompt,
    is_handover_promised,
)

BATCH = (
    "[Customer sent a photo.] [Photo shows: FOR RENT 出租 "
    "011-630 44931 011-651 44931 CY / LEONG]\n"
    "Is this unit available\n"
    "How much per month"
)
PHOTO_URL = "https://inbox.example/rails/active_storage/blobs/sign.jpg"


def _patches():
    return [
        patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"),
        patch("app.services.agent_logic.generate_conversational_response", return_value={
            "response": "Please call 011-630 44931.",
            "intent": "buyer",
            "extracted_data": {},
        }),
        patch("app.services.agent_logic.find_matching_property", return_value=None),
        patch("app.services.agent_logic.search_properties", return_value=[]),
        patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
        patch("app.services.db_services._postgres_reachable", return_value=False),
    ]


class BatchSignReplyTests(unittest.TestCase):
    def test_two_photos_and_two_questions_make_one_full_reply_and_arm_handover(self):
        patches = _patches()
        for item in patches:
            item.start()
        try:
            with self.assertLogs("app.services.agent_logic", level="INFO") as logs:
                result = process_persona_state_machine(
                    phone_number="+601200000001",
                    text=BATCH,
                    session={},
                    conversation_history="Assistant: Hello",
                    images=["img-a", "img-b"],
                    turn_intent="buyer_search",
                )
        finally:
            for item in patches:
                item.stop()
        reply = result["response"]
        self.assertEqual(result.get("handover_reason"), "photo_no_match")
        self.assertTrue(result.get("handover"))
        self.assertIn("Thanks for the image", reply)
        self.assertIn("available", reply.lower())
        self.assertIn("monthly rent", reply.lower())
        self.assertNotIn("home ihc line", reply.lower())
        self.assertNotIn("44931", reply)
        self.assertNotIn("call", reply.lower())
        self.assertTrue(any("photo_no_match armed reason=" in line for line in logs.output))
        self.assertEqual(
            result["updated_session"]["collected_data"].get("customer_category"),
            "renter",
        )
    def test_copy_has_no_internal_line_wording(self):
        for language, needle in (("en", "Thanks for the image"), ("ms", "Terima kasih"), ("zh", "谢谢您")):
            text = customer_sign_reply(language, "")
            self.assertIn(needle, text)
            self.assertNotIn("Home IHC line", text)
            self.assertNotIn("nombor Home IHC", text)
            self.assertNotIn("号码是 Home IHC", text)


class RepeatHandoverTests(unittest.TestCase):
    def test_recent_alert_skips_only_when_the_handover_is_still_in_place(self):
        now = datetime.datetime(2026, 11, 27, 9, 45, tzinfo=datetime.timezone.utc)
        recent = "2026-11-27T09:00:00+00:00"
        old = "2026-11-25T02:46:00+00:00"
        self.assertTrue(photo_admin_alert_skipped(recent, True, now))
        self.assertFalse(photo_admin_alert_skipped(recent, False, now))
        self.assertFalse(photo_admin_alert_skipped(old, True, now))
        self.assertFalse(photo_admin_alert_skipped(old, False, now))

    def test_repeat_still_writes_the_note_and_keeps_labels(self):
        notes = []
        with patch("app.services.lead_handover.send_private_note", side_effect=lambda _c, text: notes.append(text)), \
             patch("app.services.lead_handover.send_whatsapp_template") as template, \
             patch("app.services.handover_assignee.unassign_agent") as unassign:
            skipped = handover_without_specialist(
                330,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent. reason=agent_phone_only.",
                photo_urls=[PHOTO_URL],
                skip_admin_alert=True,
            )
        self.assertTrue(skipped["alert_skipped"])
        self.assertFalse(skipped["admin_alert"])
        template.assert_not_called()
        unassign.assert_not_called()
        self.assertTrue(any(PHOTO_URL in note for note in notes))

        customer = MagicMock()
        customer.id = "+601200000001"
        customer.metadata_json = {"photo_agent_alerted_at": "2026-11-25T02:46:00+00:00"}
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = customer
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: db)
        with patch("app.services.conversation_processor.apply_label") as labels, \
             patch("app.services.conversation_processor.set_priority"):
            processor.persist_state_and_labels(
                conversation_id=330,
                customer=customer,
                lead_temp="Warm",
                handover_initiated=False,
                role="customer",
                intent="renter",
                assignee_email=None,
                photo_no_match=False,
                keep_photo_handover_labels=True,
            )
        applied = labels.call_args[0][1]
        self.assertIn("tenant", applied)
        self.assertIn("photo-needs-agent", applied)
        self.assertIn("handover_initiated", applied)

    def test_image_urls_come_from_the_batch_attachments(self):
        messages = [
            {"attachments": [{"file_type": "image", "data_url": PHOTO_URL}]},
            {"attachments": [{"file_type": "image", "data_url": PHOTO_URL}]},
            {"content": "Is this unit available"},
            {"content": "How much per month"},
        ]
        self.assertEqual(image_data_urls(messages), [PHOTO_URL])


EN_BOTH = (
    "Thanks for the image. I have referred it to our team for checking, and the assigned agent will follow up with you as soon as possible. "
    "You asked whether this unit is available and what the monthly rent is. "
    "I will confirm both in this chat after the team checks. "
    "I do not have a price to share yet."
)
MS_BOTH = (
    "Terima kasih atas gambar tersebut. Saya telah merujuknya kepada pasukan kami untuk disemak, dan ejen yang ditugaskan akan membuat susulan dengan anda secepat mungkin. "
    "Anda tanya sama ada unit ini masih ada dan berapa sewa sebulan. "
    "Saya akan sahkan kedua-duanya di sini selepas pasukan semak. "
    "Saya belum ada harga untuk dikongsi."
)
ZH_BOTH = (
    "谢谢您发来的图片。我已转交给我们的团队核实，负责的经纪会尽快与您跟进。 "
    "您问这间还在不在，以及每个月租金多少。团队核对后，我会在这里告诉您这两点。我现在还不能报价格。"
)
GLUED_EN = (
    "Hi Nick! 😊 Thanks for the photo! You asked whether this unit is available "
    "and what the monthly rent is. The rent is RM 1,800. Call 011-6830 44831 or 011-4981 2233."
)
SIGN_OCR = "FOR RENT 出租 011-6830 44831 011-6831 44831 012-4981 2233 BY: LEONG"


def _persona(text, generate, images=None):
    patches = [
        patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"),
        patch("app.services.agent_logic.generate_conversational_response", return_value=generate),
        patch("app.services.agent_logic.find_matching_property", return_value=None),
        patch("app.services.agent_logic.search_properties", return_value=[]),
        patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
        patch("app.services.db_services._postgres_reachable", return_value=False),
    ]
    for item in patches:
        item.start()
    try:
        return process_persona_state_machine(
            phone_number="+601200000001",
            text=text,
            session={},
            conversation_history="Assistant: Hello",
            images=["img"] if images is None else images,
            turn_intent="buyer_search",
            contact_name="Nick",
        )
    finally:
        for item in patches:
            item.stop()


class CannedSignReplyTests(unittest.TestCase):
    def test_customer_sign_reply_ignores_the_model_and_keeps_one_greeting(self):
        cases = (
            ("en", "Is this unit available\nHow much per month", GLUED_EN, EN_BOTH, "Thanks for the image", "as soon as possible"),
            (
                "ms",
                "Unit ini masih ada? Berapa sewa sebulan?",
                "Hi Nick! 😊 Terima kasih atas gambarnya! Anda tanya sama ada unit ini masih ada.",
                MS_BOTH,
                "Terima kasih",
                "secepat mungkin",
            ),
            (
                "zh",
                "这间还在吗？每个月租金多少？",
                "Hi Nick! 😊 谢谢你发来的照片！你问这间还在不在，以及每个月租金多少。",
                ZH_BOTH,
                "谢谢",
                "尽快",
            ),
        )
        for language, own, model, expected, once, time_word in cases:
            reply = customer_sign_reply(language, own, model)
            self.assertEqual(reply, expected)
            self.assertEqual(reply.count(once), 1)
            self.assertIn(time_word, reply)
            self.assertNotIn("shortly", reply.lower())
            self.assertNotIn("Hi Nick", reply)
            self.assertNotRegex(reply, r"\bHi\s+\w+")
            self.assertEqual(reply.lower().count("you asked whether this unit is available and what the monthly rent is"), 1 if language == "en" else 0)

    def test_availability_only_and_rent_only_notes_stay(self):
        available = customer_sign_reply("en", "is it available", "Hi Nick! Thanks for the photo!")
        rent = customer_sign_reply("en", "how much per month", "Hi Nick! The price is RM 1800.")
        self.assertIn("as soon as possible", available)
        self.assertIn("You asked whether this unit is available. I will confirm that", available)
        self.assertNotIn("monthly rent is", available)
        self.assertIn("You asked about the monthly rent.", rent)
        self.assertIn("I do not have a price to share yet.", rent)
        self.assertNotIn("RM", rent)
        self.assertNotIn("1800", rent)
        self.assertNotIn("shortly", available.lower())
        self.assertNotIn("shortly", rent.lower())

    def test_time_words_survive_the_followup_filters(self):
        for language, needle in (("en", "as soon as possible"), ("ms", "secepat mungkin"), ("zh", "尽快")):
            canned = _SIGN_FOLLOWUP[language]
            self.assertIn(needle, canned)
            self.assertIn(needle, _public_sign_reply(canned, language))
            self.assertEqual(sanitize_unverified_reply(canned), canned)
            self.assertNotIn("shortly", canned.lower())
        kept = filter_unearned_followup(
            MS_BOTH,
            handover_happened=False,
            photo_no_match=True,
            language="ms",
        )
        self.assertEqual(kept, MS_BOTH)
        self.assertIn("secepat mungkin", kept)

    def test_prompt_allows_the_time_word_only_on_the_canned_line(self):
        self.assertNotIn("Thanks for the photo! I'll check this unit", OWN_LISTING_PHONE_RULE)
        self.assertIn("Do not promise a time", OWN_LISTING_PHONE_RULE)
        self.assertIn("do not greet", OWN_LISTING_PHONE_RULE)
        full = build_system_prompt(customer_sent_image=True)
        compact = build_system_prompt(compact=True, customer_sent_image=True)
        self.assertIn(OWN_LISTING_PHONE_RULE, full)
        self.assertIn(OWN_LISTING_PHONE_RULE, compact)
        self.assertIn("Do not promise that a specialist will call", full)
        self.assertIn("do not say they will be in touch right away", compact)

    def test_persona_drops_the_glued_greeting_price_and_sign_numbers(self):
        en_text = (
            "[Customer sent a photo.] [Photo shows: " + SIGN_OCR + "]\n"
            "Is this unit available\nHow much per month"
        )
        en = _persona(en_text, {
            "response": GLUED_EN,
            "intent": "buyer",
            "promises_handover": False,
            "extracted_data": {},
        })
        reply = en["response"]
        self.assertEqual(reply, EN_BOTH)
        self.assertTrue(en.get("handover"))
        self.assertTrue(en.get("promises_handover"))
        self.assertEqual(reply.count("Thanks for the image"), 1)
        self.assertEqual(reply.count("You asked whether this unit is available and what the monthly rent is"), 1)
        self.assertNotIn("Hi Nick", reply)
        self.assertNotRegex(reply, r"\bHi\s+\w+")
        self.assertIn("as soon as possible", reply)
        self.assertNotIn("shortly", reply.lower())
        self.assertNotIn("RM", reply)
        self.assertNotIn("1800", reply)
        self.assertNotIn("1,800", reply)
        for needle in ("6830", "6831", "44831", "4981"):
            self.assertNotIn(needle, reply)

        ms = _persona(
            "[Customer sent a photo.] [Photo shows: FOR RENT 011-6830 44831]\nUnit ini masih ada? Berapa sewa sebulan?",
            {
                "response": "Hi Nick! 😊 Terima kasih atas gambarnya! Harga RM 1800.",
                "intent": "tenant",
                "promises_handover": False,
                "extracted_data": {},
            },
        )
        self.assertEqual(ms["response"].count("Terima kasih"), 1)
        self.assertIn("secepat mungkin", ms["response"])
        self.assertNotIn("Hi Nick", ms["response"])
        self.assertNotIn("shortly", ms["response"].lower())
        self.assertNotIn("6830", ms["response"])
        self.assertTrue(ms.get("promises_handover"))

        zh = _persona(
            "[Customer sent a photo.] [Photo shows: FOR RENT 011-6831 44831]\n这间还在吗？每个月租金多少？",
            {
                "response": "Hi Nick! 😊 谢谢你发来的照片！租金 RM 1800。",
                "intent": "tenant",
                "promises_handover": False,
                "extracted_data": {},
            },
        )
        self.assertEqual(zh["response"].count("谢谢"), 1)
        self.assertIn("尽快", zh["response"])
        self.assertNotIn("Hi Nick", zh["response"])
        self.assertNotIn("soon", zh["response"].lower())
        self.assertNotIn("6831", zh["response"])
        self.assertNotIn("RM", zh["response"])
        self.assertTrue(zh.get("promises_handover"))


class PhotoHandoverNoteTests(unittest.TestCase):
    def test_sign_text_is_ocr_only_and_phones_keep_long_runs(self):
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: MagicMock())
        messages = [
            {"content": "[Customer sent a photo.]", "sender": {"name": "Nick"}},
            {"content": "Is this unit available"},
            {"content": "How much per month"},
            {
                "content": "This message is unavailable.",
                "content_attributes": {"is_unsupported": True},
                "attachments": [{"file_type": "image", "data_url": "https://example.invalid/gone.jpg"}],
            },
            {"content": "This message is unavailable."},
        ]
        prompt, images, _doc, _contact, errors = processor.parse_multimodal_content(messages, 330)
        self.assertEqual(images, [])
        self.assertEqual(errors, [])
        self.assertNotIn("unavailable", prompt.lower())
        self.assertIn("Is this unit available", prompt)
        self.assertIn("How much per month", prompt)
        turn = append_photo_description(prompt, SIGN_OCR)
        note = build_photo_handover_note(turn, messages, "no_candidate")
        sign_part, rest = note.split("Customer text:", 1)
        self.assertIn("011-6830 44831", sign_part)
        self.assertIn("011-6831 44831", sign_part)
        self.assertNotIn("Is this unit available", sign_part)
        self.assertNotIn("How much per month", sign_part)
        self.assertNotIn("unavailable", sign_part.lower())
        self.assertIn("Is this unit available How much per month", rest)
        self.assertNotIn("unavailable", rest.lower())
        self.assertIn("011683044831", note)
        self.assertIn("011683144831", note)
        self.assertIn("01249812233", note)
        with patch("app.services.db_services._postgres_reachable", return_value=False):
            contact = resolve_sign_contact(SIGN_OCR)
        self.assertNotIn("011683044831", contact["phones"])
        self.assertNotIn("011683144831", contact["phones"])
        self.assertNotIn("011683044831", extract_phone_candidates(SIGN_OCR))
        self.assertIn("01249812233", extract_phone_candidates(SIGN_OCR))
        runs = note_phone_runs(SIGN_OCR)
        self.assertIn("011683044831", runs)
        self.assertIn("011683144831", runs)
        self.assertIn("01249812233", runs)
        self.assertNotIn("..", note)


class PhotoAdminAlertTests(unittest.TestCase):
    def _empty_pool(self):
        return [
            patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": None}),
            patch("app.services.handover_assignee.unassign_agent", return_value=True),
            patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}),
        ]

    def test_photo_no_match_alert_says_we_will_update_in_chat_and_logs_delivery(self):
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.photo-330"}]}

        patches = self._empty_pool() + [
            patch("app.services.lead_handover.send_private_note", side_effect=_note),
            patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template),
        ]
        for item in patches:
            item.start()
        try:
            with self.assertLogs("app.services.lead_handover", level="INFO") as logs:
                result = handover_without_specialist(
                    330,
                    reason="photo_no_match",
                    note="Caption-less sign photo needs an agent.",
                    customer_name="Nick",
                    intent="renter",
                    customer_told_unit_check=True,
                )
        finally:
            for item in patches:
                item.stop()
        promise = "The customer was told we will check this unit and update them in this chat."
        alert_notes = [note for note in notes if "Admin-only handover" in note]
        self.assertTrue(alert_notes)
        self.assertIn(promise, alert_notes[0])
        self.assertNotIn("No customer contact was promised", alert_notes[0])
        remark = templates[0]["parameters"][6]
        self.assertIn(promise, remark)
        self.assertNotIn("No customer contact was promised", remark)
        self.assertTrue(result["alert"]["public_promise"])
        delivery = "\n".join(logs.output)
        self.assertIn("Admin alert delivery conv=330", delivery)
        self.assertIn("routed_to", delivery)
        self.assertIn("wamid.photo-330", delivery)
        self.assertIn("delivery_details", delivery)

    def test_other_admin_alerts_still_say_no_contact_was_promised(self):
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.other"}]}

        patches = self._empty_pool() + [
            patch("app.services.lead_handover.send_private_note", side_effect=_note),
            patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template),
        ]
        for item in patches:
            item.start()
        try:
            via_handover = handover_without_specialist(
                331,
                reason="undeliverable_131026",
                note="WhatsApp did not deliver.",
            )
        finally:
            for item in patches:
                item.stop()
        self.assertIn("No customer contact was promised", " ".join(notes))
        self.assertNotIn("The customer was told we will check this unit", " ".join(notes))
        self.assertIn("No customer contact was promised", templates[0]["parameters"][6])
        self.assertFalse(via_handover["alert"]["public_promise"])

        direct_notes = []
        service = LeadHandoverService(
            send_template_func=lambda **_kwargs: {"messages": [{"id": "wamid.direct"}]},
            send_private_note_func=lambda _cid, content: direct_notes.append(content),
            get_active_agents_func=lambda: [],
        )
        direct = service._alert_admins_no_specialist(
            conversation_id=332,
            reason="below_threshold",
            score=0,
            db=None,
            customer_name="User",
            customer_phone="+601200000001",
            intent="BUYER",
            location="Unknown",
            property_type="Shop",
            budget="Not Specified",
            conversation_summary="General unmatched inquiry",
            cw_link="",
            inbox_id=1,
            template_phone_number_id="",
        )
        self.assertIn("No customer contact was promised", direct["diagnostic"])
        self.assertNotIn("The customer was told we will check this unit", direct["diagnostic"])
        self.assertFalse(direct["public_promise"])
        self.assertTrue(direct_notes)


def _no_db():
    raise RuntimeError("no live roster in this test")


def _active_photo_session(language="en"):
    return {
        "photo_no_match": True,
        "handover_requested": "photo_no_match",
        "photo_handover_in_place": True,
        "photo_agent_alerted_at": "2026-11-30T14:00:00+00:00",
        "customer_told_unit_check": True,
        "language": language,
        "collected_data": {"name": "Nick"},
    }


class PhotoFollowupDuringHandoverTests(unittest.TestCase):
    def _followup(self, text, language):
        generate = MagicMock(return_value={"response": "Hello Nick! Please send a photo.", "intent": "buyer", "extracted_data": {}})
        patches = [
            patch("app.services.agent_logic.generate_conversational_response", generate),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", return_value=[]),
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.db_services._postgres_reachable", return_value=False),
        ]
        for item in patches:
            item.start()
        try:
            result = process_persona_state_machine(
                phone_number="+601200000330",
                text=text,
                session=_active_photo_session(language),
                conversation_history="Assistant: Thanks for the photo!",
                contact_name="Nick",
                turn_intent="buyer_search",
            )
        finally:
            for item in patches:
                item.stop()
        self.assertEqual(generate.call_count, 0)
        return result

    def test_followup_uses_canned_copy_and_does_not_ask_for_another_photo(self):
        cases = (
            (
                "en",
                "Is this unit still available? How much per month?",
                "Thanks, we've received your photo and the team is already looking into it.",
                "You asked whether this unit is available and what the monthly rent is. "
                "I will confirm both in this chat after the team checks. "
                "I do not have a price to share yet.",
            ),
            (
                "ms",
                "Unit ini masih ada? Berapa sewa sebulan?",
                "Terima kasih, kami sudah menerima gambar anda dan pasukan kami sedang melihatnya.",
                "Anda tanya sama ada unit ini masih ada dan berapa sewa sebulan. "
                "Saya akan sahkan kedua-duanya di sini selepas pasukan semak. "
                "Saya belum ada harga untuk dikongsi.",
            ),
            (
                "zh",
                "这间还在吗？每个月租金多少？",
                "谢谢，我们已经收到您的照片，团队正在查看。",
                "您问这间还在不在，以及每个月租金多少。团队核对后，我会在这里告诉您这两点。我现在还不能报价格。",
            ),
        )
        for language, text, ack, note in cases:
            result = self._followup(text, language)
            reply = result["response"]
            self.assertFalse(result.get("handover"), language)
            self.assertIsNone(result.get("handover_reason"))
            self.assertTrue(result.get("photo_followup"), language)
            self.assertFalse(result.get("promises_handover"), language)
            self.assertIn(ack, reply)
            self.assertIn(note, reply)
            self.assertNotIn("Nick", reply)
            self.assertNotIn("Hello", reply)
            self.assertNotIn("Hi ", reply)
            self.assertNotIn("screenshot", reply.lower())
            self.assertNotIn("shop", reply.lower())
            self.assertNotIn("link", reply.lower())
            self.assertNotIn("RM", reply)
            self.assertEqual(reply.count(ack), 1)

    def test_execute_does_not_open_another_handover(self):
        session = _active_photo_session()
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: MagicMock())

        class _Lock:
            def __enter__(self):
                return None

            def __exit__(self, *args):
                return False

        with patch("app.services.conversation_processor.SessionManager.lock_session", return_value=_Lock()), \
             patch("app.services.conversation_processor.SessionManager.get_session", return_value=session), \
             patch("app.services.conversation_processor.SessionManager.save_session"), \
             patch("app.services.agent_logic.generate_conversational_response") as generate, \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"), \
             patch("app.services.agent_logic.find_matching_property", return_value=None), \
             patch("app.services.agent_logic.search_properties", return_value=[]):
            _agent, _session, _intent, response, handover_initiated, _temp, _images = (
                processor.execute_persona_state_machine(
                    phone_number="+601200000330",
                    contact_name="Nick",
                    role="customer",
                    final_prompt_text="Is this unit still available? How much per month?",
                    conversation_history="Assistant: Thanks for the photo!",
                    latest_doc_struct=None,
                    turn_intent="buyer_search",
                    combined_images=[],
                    db_context={"role": "customer", "data": {}},
                    is_seller_intent=False,
                    reset_cutoff_ts=0.0,
                )
            )
        self.assertFalse(handover_initiated)
        self.assertIn("Thanks, we've received your photo and the team is already looking into it.", response)
        self.assertNotIn("The photo is already with the team.", response)
        self.assertIn("I do not have a price to share yet.", response)
        self.assertEqual(generate.call_count, 0)


class AdminAlertDedupeTests(unittest.TestCase):
    def setUp(self):
        clear_admin_alert_dedupe()

    def _service(self):
        self.templates = []
        self.notes = []

        def _template(**kwargs):
            self.templates.append(kwargs)
            return {"messages": [{"id": "wamid.dedupe"}]}

        return LeadHandoverService(
            get_active_agents_func=lambda: [],
            send_template_func=_template,
            send_contact_func=MagicMock(),
            send_private_note_func=lambda _cid, content: self.notes.append(content),
            apply_label_func=MagicMock(),
            set_priority_func=MagicMock(),
            update_status_func=MagicMock(),
            get_or_create_contact_func=MagicMock(return_value=1),
            create_conversation_func=MagicMock(return_value=2),
            session_factory=_no_db,
            default_fallback_admins=["+601165144931"],
        )

    def _alert(self, service, conversation_id, **kwargs):
        return service._alert_admins_no_specialist(
            conversation_id=conversation_id,
            reason="below_threshold",
            score=0,
            db=None,
            customer_name="Nick",
            customer_phone="+601200000330",
            intent="BUYER",
            location="Bentong",
            property_type="Land",
            budget="Not Specified",
            conversation_summary="follow up",
            cw_link="",
            inbox_id=1,
            template_phone_number_id="",
            **kwargs,
        )

    def test_second_alert_during_active_handover_is_suppressed(self):
        service = self._service()
        with self.assertLogs("app.services.lead_handover", level="INFO") as logs:
            first = self._alert(service, 881, handover_active=True, alert_already_sent=False)
            second = self._alert(service, 881, handover_active=True)
        self.assertEqual(first["status"], "below_threshold")
        self.assertFalse(first.get("alert_suppressed"))
        self.assertEqual(len(self.templates), 1)
        self.assertTrue(second.get("alert_suppressed"))
        self.assertEqual(second["routed_to"], [])
        self.assertEqual(len(self.templates), 1)
        blob = "\n".join(logs.output)
        self.assertIn("Admin alert delivery conv=881", blob)
        self.assertIn("Admin alert suppressed conv=881 reason=handover_active", blob)
        self.assertEqual(blob.count("Admin alert delivery conv=881"), 1)

    def test_session_flag_suppresses_without_a_prior_send_in_this_process(self):
        service = self._service()
        with self.assertLogs("app.services.lead_handover", level="INFO") as logs:
            skipped = self._alert(
                service, 882, handover_active=True, alert_already_sent=True
            )
        self.assertTrue(skipped.get("alert_suppressed"))
        self.assertEqual(self.templates, [])
        self.assertIn(
            "Admin alert suppressed conv=882 reason=handover_active",
            "\n".join(logs.output),
        )
        self.assertNotIn("Admin alert delivery conv=882", "\n".join(logs.output))

    def test_below_threshold_after_a_promise_does_not_say_no_contact_was_promised(self):
        service = self._service()
        result = service.dispatch(
            conversation_id=884,
            customer_name="Nick",
            customer_phone="+601200000330",
            intent="buyer",
            location="Bentong",
            property_type="Land",
            budget="Not Specified",
            conversation_summary="Photo handover was armed earlier",
            raw_inquiry_text="Is this unit still available?",
            customer_told_unit_check=True,
            handover_active=True,
            alert_already_sent=False,
        )
        promise = "The customer was told we will check this unit and update them in this chat."
        self.assertEqual(result["status"], "below_threshold")
        self.assertFalse(result.get("alert_suppressed"))
        self.assertTrue(result["public_promise"])
        self.assertIn(promise, result["diagnostic"])
        self.assertNotIn("No customer contact was promised", result["diagnostic"])
        self.assertTrue(self.templates)
        self.assertIn(promise, self.templates[0]["parameters"][6])
        self.assertNotIn("No customer contact was promised", self.templates[0]["parameters"][6])

        plain = self._service()
        unchanged = plain.dispatch(
            conversation_id=885,
            customer_name="Nick",
            customer_phone="+601200000330",
            intent="buyer",
            location="Bentong",
            property_type="Shop",
            budget="Not Specified",
            conversation_summary="Ordinary unmatched inquiry",
            raw_inquiry_text="looking at a shop",
        )
        self.assertIn("No customer contact was promised", unchanged["diagnostic"])
        self.assertNotIn(promise, unchanged["diagnostic"])


class PhotoPlusSeparateQuestionTests(unittest.TestCase):
    def test_land_question_keeps_the_listing_reply_on_the_photo_line(self):
        searches = []
        generated = []

        def _search(criteria, limit=5):
            searches.append(dict(criteria or {}))
            return [{
                "id": "land-1",
                "title": "Bentong Agricultural Land",
                "city": "Bentong",
                "status": "For Sale",
            }]

        def _generate(text="", available_properties=None, **kwargs):
            generated.append(text or "")
            if "any land for sale" in (text or "").lower() and "[photo shows:" not in (text or "").lower():
                self.assertTrue(available_properties)
                return {
                    "response": (
                        "Hello Nick! 😊 Thanks for your message. "
                        "We have agricultural land for sale in Bentong."
                    ),
                    "intent": "buyer",
                    "extracted_data": {},
                    "promises_handover": False,
                }
            return {
                "response": "Hello Nick! 😊 Please share a screenshot of the shop.",
                "intent": "buyer",
                "extracted_data": {},
                "promises_handover": False,
            }

        text = (
            "Hi, any land for sale in Bentong?\n"
            "[Customer sent a photo.] [Photo shows: FOR RENT 011-651 44981 011-651 44931 CY / LEONG]"
        )
        patches = [
            patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"),
            patch("app.services.agent_logic.generate_conversational_response", side_effect=_generate),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", side_effect=_search),
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.db_services._postgres_reachable", return_value=False),
        ]
        for item in patches:
            item.start()
        try:
            result = process_persona_state_machine(
                phone_number="+601200000330",
                text=text,
                session={},
                conversation_history="Assistant: Hello",
                images=["sign-a", "sign-b"],
                turn_intent="buyer_search",
                contact_name="Nick",
            )
        finally:
            for item in patches:
                item.stop()
        reply = result["response"]
        self.assertEqual(result.get("handover_reason"), "photo_no_match")
        self.assertIn("Thanks for the image", reply)
        self.assertEqual(reply.lower().count("thanks for the image"), 1)
        self.assertIn("We have agricultural land for sale in Bentong.", reply)
        self.assertNotIn("Hello Nick", reply)
        self.assertNotIn("Nick", reply)
        self.assertNotIn("screenshot", reply.lower())
        self.assertNotIn("shop", reply.lower())
        self.assertNotIn("44931", reply)
        self.assertTrue(any(
            "any land for sale in bentong" in item.lower() and "[photo shows:" not in item.lower()
            for item in generated
        ))
        self.assertTrue(any(
            str(item.get("location") or "").lower() == "bentong"
            and "land" in str(item.get("property_type") or "").lower()
            for item in searches
        ))

    def test_two_photos_are_labelled_and_the_note_has_no_double_period(self):
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: MagicMock())
        messages = [
            {"content": "Hi, any land for sale in Bentong?"},
            {"attachments": [{"file_type": "image", "data_url": "https://example.invalid/sign-1.jpg"}]},
            {"attachments": [{"file_type": "image", "data_url": "https://example.invalid/sign-2.jpg"}]},
        ]
        with patch(
            "app.services.conversation_processor.describe_customer_photos",
            side_effect=["FOR RENT 01165144981 CY / LEONG.", "FOR RENT 01165144931 LEONG."],
        ):
            turn = processor.text_with_customer_photo(
                "Hi, any land for sale in Bentong?",
                ["img-a", "img-b"],
                None,
            )
        self.assertEqual(turn.lower().count("[photo shows:"), 2)
        note = build_photo_handover_note(turn, messages, "agent_phone_only")
        self.assertIn("Sign 1:", note)
        self.assertIn("Sign 2:", note)
        self.assertNotIn("Sign text:", note)
        sign_1, sign_2 = note.split("Sign 2:", 1)
        self.assertIn("01165144981", sign_1)
        self.assertNotIn("01165144931", sign_1)
        self.assertIn("01165144931", sign_2)
        self.assertIn("Hi, any land for sale in Bentong?", note)
        self.assertNotIn("..", note)
        self.assertIn("reason=agent_phone_only.", note)


class ResolveReopenHandoverTests(unittest.TestCase):
    def _empty_pool(self):
        return [
            patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": None}),
            patch("app.services.handover_assignee.unassign_agent", return_value=True),
            patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}),
            patch("app.services.lead_handover.send_private_note"),
            patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "wamid.reopen"}]}),
        ]

    def test_resolve_clears_flags_and_the_next_photo_alerts_once(self):
        clear_admin_alert_dedupe()
        remember_admin_alert(330)
        session = {
            "photo_no_match": True,
            "photo_agent_alerted_at": "2026-12-02T04:00:00+00:00",
            "admin_alert_sent_at": "2026-12-02T04:00:00+00:00",
            "photo_handover_in_place": True,
            "handover_requested": "photo_no_match",
            "customer_told_unit_check": True,
            "collected_data": {"name": "Nick"},
        }
        metadata = dict(session)
        written = {}

        def _save_meta(cleaned):
            written["metadata"] = cleaned

        def _read_labels():
            return ["tenant", "photo-needs-agent", "handover_initiated", "hot"]

        cleared = clear_photo_handover_state(
            330,
            phone_number="+60126761818",
            session=session,
            metadata=metadata,
            save_metadata=_save_meta,
            read_labels=_read_labels,
            write_labels=lambda kept: written.setdefault("labels", kept),
            reason="resolved",
        )
        self.assertTrue(cleared["cleared"])
        self.assertFalse(session.get("photo_no_match"))
        self.assertIsNone(session.get("photo_agent_alerted_at"))
        self.assertIsNone(session.get("admin_alert_sent_at"))
        self.assertNotEqual(session.get("handover_requested"), "photo_no_match")
        self.assertNotIn("photo_no_match", written["metadata"])
        self.assertNotIn("photo_agent_alerted_at", written["metadata"])
        self.assertNotIn("admin_alert_sent_at", written["metadata"])
        self.assertEqual(written["labels"], ["tenant", "hot"])
        self.assertFalse(admin_alert_recorded(330))

        patches = self._empty_pool()
        for item in patches:
            item.start()
        try:
            fresh = handover_without_specialist(
                330,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent. reason=no_candidate.",
                customer_told_unit_check=True,
                handover_active=False,
                alert_already_sent=False,
            )
            again = handover_without_specialist(
                330,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent. reason=no_candidate.",
                customer_told_unit_check=True,
                handover_active=True,
                alert_already_sent=True,
            )
        finally:
            for item in patches:
                item.stop()
        self.assertTrue(fresh["admin_alert"])
        self.assertTrue(fresh["unassigned"])
        self.assertFalse(fresh.get("alert_suppressed"))
        self.assertTrue(again.get("alert_skipped"))
        self.assertFalse(again["admin_alert"])
        self.assertFalse(again["unassigned"])

    def test_template_is_sent_once_across_reopen_then_deduped(self):
        clear_admin_alert_dedupe()
        templates = []
        unassigns = []

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.once"}]}

        def _unassign(conversation_id):
            unassigns.append(conversation_id)
            return True

        patches = [
            patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": None}),
            patch("app.services.handover_assignee.unassign_agent", side_effect=_unassign),
            patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}),
            patch("app.services.lead_handover.send_private_note"),
            patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template),
        ]
        for item in patches:
            item.start()
        try:
            fresh = handover_without_specialist(
                330,
                reason="photo_no_match",
                note="Fresh sign after reopen.",
                handover_active=False,
                alert_already_sent=False,
                customer_told_unit_check=True,
            )
            duplicate = handover_without_specialist(
                330,
                reason="photo_no_match",
                note="Second sign while the handover is still open.",
                handover_active=True,
                alert_already_sent=True,
                customer_told_unit_check=True,
            )
        finally:
            for item in patches:
                item.stop()
        self.assertTrue(fresh["unassigned"])
        self.assertEqual(unassigns, [330])
        sent_once = len(templates)
        self.assertGreaterEqual(sent_once, 1)
        self.assertTrue(duplicate.get("alert_skipped"))
        self.assertFalse(duplicate["admin_alert"])
        self.assertEqual(len(templates), sent_once)
        self.assertEqual(len(unassigns), 1)

    def test_older_resolve_does_not_clear_an_open_handover(self):
        alerted = "2026-12-02T04:40:00+00:00"
        older = [{
            "content": "Conversation was marked resolved by AI Agent",
            "created_at": datetime.datetime(2026, 12, 2, 4, 0, tzinfo=datetime.timezone.utc).timestamp(),
        }]
        newer = [{
            "content": "Conversation was marked resolved by AI Agent",
            "created_at": datetime.datetime(2026, 12, 2, 4, 41, tzinfo=datetime.timezone.utc).timestamp(),
        }]
        self.assertFalse(reopened_handover_should_clear(older, alerted))
        self.assertTrue(reopened_handover_should_clear(newer, alerted))
        self.assertTrue(reopened_handover_should_clear(
            [{"conversation": {"status": "resolved"}, "content": "hi"}],
            alerted,
        ))

    def test_reopen_detector_clears_only_when_resolve_is_newer(self):
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: MagicMock())
        customer = MagicMock()
        customer.metadata_json = {
            "photo_no_match": True,
            "photo_agent_alerted_at": "2026-12-02T04:40:00+00:00",
            "admin_alert_sent_at": "2026-12-02T04:40:00+00:00",
        }
        session = {
            "photo_no_match": True,
            "photo_agent_alerted_at": "2026-12-02T04:40:00+00:00",
            "admin_alert_sent_at": "2026-12-02T04:40:00+00:00",
        }
        newer = [{
            "content": "Conversation was marked resolved by AI Agent",
            "created_at": datetime.datetime(2026, 12, 2, 4, 41, tzinfo=datetime.timezone.utc).timestamp(),
        }]
        with patch("app.services.conversation_processor.SessionManager.get_session", return_value=dict(session)), \
             patch("app.services.conversation_processor.get_conversation_messages", return_value=newer), \
             patch("app.services.handover_lifecycle.clear_photo_handover_for_conversation") as clear:
            self.assertTrue(processor.release_reopened_photo_handover(330, customer, "+60126761818", []))
        clear.assert_called_once()
        self.assertEqual(clear.call_args.kwargs["reason"], "reopened")

        with patch("app.services.conversation_processor.SessionManager.get_session", return_value=dict(session)), \
             patch("app.services.conversation_processor.get_conversation_messages", return_value=[]), \
             patch("app.services.handover_lifecycle.clear_photo_handover_for_conversation") as clear:
            self.assertFalse(processor.release_reopened_photo_handover(330, customer, "+60126761818", []))
        clear.assert_not_called()

    def test_status_webhook_clears_a_resolved_conversation(self):
        payload = {
            "event": "conversation_status_changed",
            "id": 330,
            "status": "resolved",
            "meta": {"sender": {"phone_number": "+60126761818"}},
        }
        with patch("app.services.handover_lifecycle.clear_photo_handover_for_conversation") as clear:
            result = handle_status_changed(payload)
        self.assertEqual(result["status"], "handover_cleared")
        clear.assert_called_once()
        self.assertEqual(clear.call_args.args[0], 330)
        self.assertEqual(clear.call_args.kwargs["reason"], "resolved")
        ignored = handle_status_changed({"id": 330, "status": "open"})
        self.assertEqual(ignored["status"], "ignored")

    def test_unmatched_sign_temperature_stays_warm(self):
        self.assertEqual(cap_unmatched_sign_temperature("Hot", True), "Warm")
        self.assertEqual(cap_unmatched_sign_temperature("Warm", True), "Warm")
        self.assertEqual(cap_unmatched_sign_temperature("Hot", False), "Hot")


class PhotoStatusWordingAndGreetingTests(unittest.TestCase):
    def test_repeat_photo_wording_is_warm_and_the_curt_line_is_gone(self):
        self.assertEqual(
            _PHOTO_ALREADY_WITH_TEAM["en"],
            "Thanks, we've received your photo and the team is already looking into it.",
        )
        self.assertIn("Terima kasih", _PHOTO_ALREADY_WITH_TEAM["ms"])
        self.assertIn("谢谢", _PHOTO_ALREADY_WITH_TEAM["zh"])
        curt = (
            "The photo is already with the team.",
            "Gambar itu sudah bersama pasukan kami.",
            "照片已经在团队这里了。",
        )
        root = os.path.join(backend_dir, "app", "services")
        for name in os.listdir(root):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as handle:
                text = handle.read()
            for line in curt:
                self.assertNotIn(line, text, name)
        first = _SIGN_FOLLOWUP["en"]
        self.assertIn("Thanks for the image. I have referred it to our team for checking, and the assigned agent will follow up with you as soon as possible.", first)

    def test_greeting_during_open_handover_is_not_the_photo_status_line(self):
        generate = MagicMock(return_value={
            "response": "Hello! How can I help you today?",
            "intent": "general",
            "extracted_data": {},
        })
        session = _active_photo_session()
        session["current_agent"] = "RENTER"
        session["collected_data"]["customer_category"] = "renter"
        patches = [
            patch("app.services.agent_logic.generate_conversational_response", generate),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", return_value=[]),
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.db_services._postgres_reachable", return_value=False),
        ]
        for item in patches:
            item.start()
        try:
            result = process_persona_state_machine(
                phone_number="+601200000330",
                text="HI",
                session=session,
                conversation_history="Assistant: Thanks for the photo!",
                contact_name="Nick",
                turn_intent="general",
            )
        finally:
            for item in patches:
                item.stop()
        reply = result["response"]
        self.assertEqual(reply, "Hello! How can I help you today?")
        self.assertNotIn("already with the team", reply.lower())
        self.assertNotIn("already looking", reply.lower())
        self.assertFalse(result.get("handover"))
        self.assertTrue(result.get("photo_followup"))
        self.assertTrue(result.get("low_signal_turn"))
        self.assertTrue(is_low_signal_turn("HI"))
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(result["updated_session"].get("current_agent"), "RENTER")

    def test_new_question_during_open_handover_is_answered_normally(self):
        generate = MagicMock(return_value={
            "response": "We do have agricultural land around Bentong.",
            "intent": "buyer",
            "extracted_data": {},
        })
        patches = [
            patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"),
            patch("app.services.agent_logic.generate_conversational_response", generate),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", return_value=[]),
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.db_services._postgres_reachable", return_value=False),
        ]
        for item in patches:
            item.start()
        try:
            result = process_persona_state_machine(
                phone_number="+601200000330",
                text="Any agricultural land for sale in Bentong?",
                session=_active_photo_session(),
                conversation_history="Assistant: Thanks for the photo!",
                contact_name="Nick",
                turn_intent="buyer_search",
            )
        finally:
            for item in patches:
                item.stop()
        reply = result["response"]
        self.assertIn("agricultural land", reply)
        self.assertNotIn("already looking", reply.lower())
        self.assertNotIn("already with the team", reply.lower())
        self.assertFalse(result.get("handover"))
        self.assertTrue(result.get("photo_followup"))

    def test_resend_uses_the_repeat_line_not_the_first_photo_line(self):
        generate = MagicMock(return_value={
            "response": "Please call the number on the sign.",
            "intent": "tenant",
            "extracted_data": {},
        })
        patches = [
            patch("app.services.agent_logic.classify_turn_intent", return_value="buyer_search"),
            patch("app.services.agent_logic.generate_conversational_response", generate),
            patch("app.services.agent_logic.find_matching_property", return_value=None),
            patch("app.services.agent_logic.search_properties", return_value=[]),
            patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"),
            patch("app.services.db_services._postgres_reachable", return_value=False),
        ]
        text = "[Customer sent a photo.] [Photo shows: FOR RENT 出租 011-6830 44831]"
        for item in patches:
            item.start()
        try:
            result = process_persona_state_machine(
                phone_number="+601200000330",
                text=text,
                session=_active_photo_session(),
                conversation_history="Assistant: Thanks for the photo!",
                images=["img"],
                contact_name="Nick",
                turn_intent="buyer_search",
            )
        finally:
            for item in patches:
                item.stop()
        reply = result["response"]
        self.assertIn(_PHOTO_ALREADY_WITH_TEAM["en"], reply)
        self.assertNotIn("I'll check this unit", reply)
        self.assertNotIn("already with the team", reply.lower())
        self.assertTrue(result.get("handover"))

    def test_greeting_does_not_downgrade_temperature_or_replace_labels(self):
        customer = MagicMock()
        customer.id = "+601200000330"
        customer.metadata_json = {"lead_temp": "Warm", "photo_handover_in_place": True}
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = customer
        processor = ConversationQueueProcessor(redis_client=MagicMock(), session_factory=lambda: db)
        session = _active_photo_session()
        session["current_agent"] = "RENTER"
        session["collected_data"]["customer_category"] = "renter"
        generate = MagicMock(return_value={
            "response": "Hello! How can I help you today?",
            "intent": "general",
            "extracted_data": {},
        })

        class _Lock:
            def __enter__(self):
                return None

            def __exit__(self, *args):
                return False

        with patch("app.services.conversation_processor.SessionManager.lock_session", return_value=_Lock()), \
             patch("app.services.conversation_processor.SessionManager.get_session", return_value=session), \
             patch("app.services.conversation_processor.SessionManager.save_session"), \
             patch("app.services.agent_logic.generate_conversational_response", generate), \
             patch("app.services.agent_logic.MultiIntentMemoryTracker.persist_customer_memory"), \
             patch("app.services.agent_logic.find_matching_property", return_value=None), \
             patch("app.services.agent_logic.search_properties", return_value=[]), \
             patch("app.services.db_services._postgres_reachable", return_value=False):
            _agent, saved, intent, response, handover, lead_temp, _images = (
                processor.execute_persona_state_machine(
                    phone_number="+601200000330",
                    contact_name="Nick",
                    role="customer",
                    final_prompt_text="HI",
                    conversation_history="Assistant: Thanks for the photo!",
                    latest_doc_struct=None,
                    turn_intent="general",
                    combined_images=[],
                    db_context={"role": "customer", "data": {}},
                    is_seller_intent=False,
                    reset_cutoff_ts=0.0,
                    customer=customer,
                )
            )
        self.assertIn("How can I help", response)
        self.assertNotIn("already with the team", response.lower())
        self.assertNotIn("already looking", response.lower())
        self.assertFalse(handover)
        self.assertEqual(lead_temp, "Warm")
        self.assertEqual(intent, "renter")
        self.assertEqual(saved.get("current_agent"), "RENTER")
        with patch("app.services.conversation_processor.apply_label") as labels, \
             patch("app.services.conversation_processor.set_priority") as priority:
            processor.persist_state_and_labels(
                conversation_id=330,
                customer=customer,
                lead_temp="Cold",
                handover_initiated=False,
                role="customer",
                intent="general",
                assignee_email=None,
                low_signal_turn=True,
            )
        labels.assert_not_called()
        priority.assert_not_called()
        self.assertEqual(customer.metadata_json.get("lead_temp"), "Warm")


if __name__ == "__main__":
    unittest.main()
