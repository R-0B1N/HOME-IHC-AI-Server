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

    def test_send_message_never_records_an_empty_customer_reply(self):
        from app.services.outbound_capture import capture_events

        bucket = []
        token = capture_events.set(bucket)
        try:
            send_message(1, "")
            send_message(1, None)
            send_message(1, "   ")
        finally:
            capture_events.reset(token)
        sent = [event for event in bucket if event.get("kind") == "customer_message"]
        self.assertEqual(len(sent), 3)
        for event in sent:
            self.assertTrue(str(event.get("content") or "").strip())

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
