"""Round 17 core gates: empty sends, category rules, photo handover, land size."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests import test_qa_rerun_regressions as _qa
from app.services.agent_logic import _listing_line
from app.services.chatwoot import send_message
from app.services.conversation_processor import finalize_customer_reply


class Round17CoreGateTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_empty_none_and_whitespace_model_replies_are_never_sent_empty(self):
        for reply in ("", None, "   "):
            report = self._run_live(
                [
                    {"text": "Hi, looking for land in Bentong"},
                    {"text": "Personal buyer"},
                    {"role": "resolve", "text": ""},
                    {"text": "Hi again, still interested in Bentong land"},
                ],
                intent="buyer_search",
                reply=reply,
            )
            for turn in report["turns"]:
                if turn.get("role") not in {None, "customer"}:
                    continue
                self.assertTrue((turn.get("reply") or "").strip(), reply)

    def test_unbound_empty_send_is_not_posted(self):
        from app.services.outbound_capture import capture_events

        bucket = []
        token = capture_events.set(bucket)
        try:
            results = [send_message(1, ""), send_message(1, None), send_message(1, "   ")]
        finally:
            capture_events.reset(token)
        self.assertTrue(all(item == {"skipped": "empty"} for item in results))
        self.assertFalse(any(event.get("kind") == "customer_message" for event in bucket))
        self.assertEqual(sum(1 for event in bucket if event.get("kind") == "send_invariant_empty"), 3)

    def test_viewing_acknowledgement_send_is_unchanged(self):
        from app.services.chatwoot import send_message_with_attachment
        from app.services.outbound_capture import capture_events

        caption = (
            "Dear Customer, here is your Customer Property Viewing Acknowledgement "
            "(Form No: VA-1). The assigned agent will contact you to confirm the viewing."
        )
        captured = {}

        class _Resp:
            status_code = 200
            def raise_for_status(self):
                return None
            def json(self):
                return {"id": 1}

        def _post(method, url, headers=None, data=None, files=None, **_kwargs):
            captured["content"] = (data or {}).get("content")
            return _Resp()

        with patch("app.services.chatwoot._chatwoot_http", side_effect=_post), \
             patch("app.services.chatwoot.is_outbound_blocked", return_value=False):
            send_message_with_attachment(22, caption, "ack.pdf", b"%PDF", "application/pdf")
        self.assertEqual(captured.get("content"), caption)

    def test_nurture_send_is_unchanged(self):
        from app.services.outbound_capture import capture_events

        text = "Just checking in. The assigned agent will contact you to confirm the viewing."
        bucket = []
        token = capture_events.set(bucket)
        try:
            send_message(33, text)
        finally:
            capture_events.reset(token)
        posted = [event.get("content") for event in bucket if event.get("kind") == "customer_message"]
        self.assertEqual(posted, [text])

    def test_interleaved_conversations_do_not_share_reply_context(self):
        from app.services.chatwoot import bind_public_reply_context, reset_public_reply_context
        from app.services.outbound_capture import capture_events

        bucket = []
        token = capture_events.set(bucket)
        first = bind_public_reply_context(
            41,
            {"language": "ms", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            "Saya nak beli tanah",
        )
        try:
            send_message(42, "The assigned agent will contact you to confirm the viewing.")
            send_message(41, "")
        finally:
            reset_public_reply_context(first)
            capture_events.reset(token)
        posted = {event.get("conversation_id"): event.get("content") for event in bucket if event.get("kind") == "customer_message"}
        self.assertEqual(posted.get(42), "The assigned agent will contact you to confirm the viewing.")
        self.assertTrue(str(posted.get(41) or "").strip())
        self.assertNotEqual(posted.get(41), posted.get(42))

    def test_finalize_is_idempotent_on_the_replay_corpus(self):
        corpus = (
            "",
            "   ",
            "Thanks, I have noted that.",
            "https://my.mecard.my/1733211127). I have several listings.",
            "Pejabat dibuka. Where is the property located?",
            "I have referred it to our team and the agent will follow up.",
            "What is your budget? Which area are you looking in?",
            "Berikut ialah hartanah yang sepadan: Tanah Getah, 9 ekar, di Bentong, RM900,000. Berapakah bajet anda?",
        )
        session = {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}}
        for text in corpus:
            once = finalize_customer_reply(text, dict(session), turn_text="Personal buyer")
            twice = finalize_customer_reply(once, dict(session), turn_text="Personal buyer")
            self.assertEqual(twice, once, text)

    def test_personal_buyer_survives_adversarial_agent_and_seller_labels(self):
        cases = (
            ("Personal buyer", "en"),
            ("Pembeli peribadi", "ms"),
            ("我是买家", "zh"),
        )
        for phrase, _language in cases:
            for label in ("agent_inquiry", "seller_intake"):
                report = self._run_live(
                    [
                        {"text": "Hi"},
                        {"text": phrase},
                        {"role": "resolve", "text": ""},
                        {"text": "Still looking"},
                    ],
                    intent=label,
                    reply="What is your agency name?",
                )
                buyer_turn = report["turns"][1]
                self.assertEqual(buyer_turn["lead_fields"].get("category"), "buyer", phrase)
                self.assertNotIn("agency name", (buyer_turn.get("reply") or "").lower())
                after = report["turns"][-1]
                self.assertEqual(after["lead_fields"].get("category"), "buyer", phrase)
                self.assertNotIn("agency", (after.get("reply") or "").lower())

    def test_referral_wording_without_handover_is_replaced(self):
        session = {
            "language": "en",
            "collected_data": {"customer_category": "buyer", "location": "Bentong"},
        }
        cleaned = finalize_customer_reply(
            "Thanks for the image. I have referred it to our team for checking, and the assigned agent will follow up with you as soon as possible.",
            session,
            turn_text="here is the photo",
        )
        self.assertNotIn("referred", cleaned.lower())
        self.assertNotIn("follow up", cleaned.lower())
        self.assertTrue(cleaned.strip())

    def test_s06_land_size_from_the_first_message_is_not_asked_again(self):
        report = self._run_live(
            [{"text": "Hi, good day. We are sourcing agricultural plantation land for lease, about 300 acres."}],
            intent="tenant_search",
            reply="STUB",
        )
        reply = (report["turns"][0].get("reply") or "").lower()
        self.assertNotIn("what land size", reply)
        self.assertNotIn("industrial or commercial", reply)

    def test_resort_listing_uses_the_resort_label(self):
        item = {
            "title": "Bukit Tinggi Agro-Tourism Resort Land",
            "property_type_sub": "Agricultural Land",
            "acres": 3.8,
            "price": 900000,
        }
        self.assertIn("度假农业地", _listing_line(item, "zh", "Bukit Tinggi"))
        self.assertIn("Tanah Pertanian Peranginan", _listing_line(item, "ms", "Bukit Tinggi"))


if __name__ == "__main__":
    unittest.main()
