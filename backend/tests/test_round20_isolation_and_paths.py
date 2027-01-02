"""Round 20: synthetic purge guard, budget numerals, photo reply, and language."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_processor import finalize_customer_reply
from app.services.conversation_simulator import MemoryRedis, SimulatorInputError, purge_synthetic_identity
from app.services.role_contract import own_buyer_budget
from tests import test_qa_rerun_regressions as _qa


class Round20IsolationAndPathTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_purge_refuses_a_real_phone_or_a_low_conversation_id(self):
        store = MemoryRedis()
        with self.assertRaises(SimulatorInputError):
            purge_synthetic_identity("+60123456789", 8000001, store)
        with self.assertRaises(SimulatorInputError):
            purge_synthetic_identity("+60000000123", 7999999, store)
        store.set("session:+60000000123", "keep")
        purge_synthetic_identity("+60000000123", 8000001, store)
        self.assertIsNone(store.get("session:+60000000123"))

    def test_budget_numerals(self):
        cases = {
            "预算大约五十万令吉": "RM500,000",
            "五十万": "RM500,000",
            "50万": "RM500,000",
            "1.2百万": "RM1,200,000",
            "500k": "RM500,000",
            "500 ribu": "RM500,000",
            "setengah juta": "RM500,000",
            "1.2 juta": "RM1,200,000",
        }
        for text, expected in cases.items():
            self.assertEqual(own_buyer_budget(text), expected, text)

    def test_zh_budget_is_stored_and_not_reasked(self):
        report = self._run_live(
            [
                {"text": "你好"},
                {"text": "个人买家"},
                {"text": "我想在文冬买农业地"},
                {"text": "预算大约五十万令吉"},
            ],
            intent="buyer_search",
            reply="STUB",
        )
        budget_turn = report["turns"][3]
        self.assertIn("500", str(budget_turn["lead_fields"].get("budget") or ""))
        self.assertNotIn("预算", budget_turn.get("reply") or "")

    def test_english_reply_in_a_zh_chat_is_replaced_unless_english_was_requested(self):
        session = {"language": "zh", "collected_data": {"customer_category": "buyer", "location": "Bentong"}}
        leaked = finalize_customer_reply(
            "We can continue in English. For example Bentong, Temerloh / Mentakab, or Raub.",
            dict(session),
            turn_text="还有其他的吗？",
        )
        self.assertNotIn("continue in English", leaked)
        self.assertRegex(leaked, r"[\u4e00-\u9fff]")
        kept = finalize_customer_reply(
            "We can continue in English. The assigned agent will contact you as soon as possible.",
            {"language": "zh", "handover_event_fired": True, "collected_data": {}},
            turn_text="Sorry, can we continue in English please?",
        )
        self.assertIn("continue in English", kept)

    def test_text_only_turn_does_not_use_the_photo_reply(self):
        report = self._run_live(
            [{"text": "Hi, good day. We are sourcing agricultural plantation land for lease, about 300 acres."}],
            intent="tenant_search",
            reply="STUB",
        )
        reply = (report["turns"][0].get("reply") or "").lower()
        self.assertEqual(report["turns"][0].get("vision_reads"), 0)
        self.assertNotIn("received your photo", reply)
        self.assertNotIn("收到您的照片", report["turns"][0].get("reply") or "")

    def test_s08_followup_label_stays_buyer(self):
        report = self._run_live(
            [
                {"text": "Hi, I'm a buyer"},
                {"text": "Can I send you a photo?"},
                {"text": "sure"},
                {"text": "", "images": 1, "vision_text": "Photo of a house, no signboard, no text"},
                {"text": "Hi"},
            ],
            intent="seller_intake",
            reply="STUB",
        )
        follow = report["turns"][4]
        self.assertEqual(follow["lead_fields"].get("category"), "buyer")
        self.assertNotIn("seller", follow.get("labels") or [])


if __name__ == "__main__":
    unittest.main()
