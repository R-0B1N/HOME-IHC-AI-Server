"""Round 27: zh rent listings, buyer lock, free questions, repeated card asks."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.role_contract import category_evidence
from tests import test_qa_rerun_regressions as _qa

ZH_BAD = "目前在文冬有 Prime Spot 的店面以及 Bentong Prima 的转角店面出租，请问您是寻找住宅还是商业用途的单位？"
LEASE = (
    "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
    "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
    "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
)
MS_NO_TOWN = "Untuk kegunaan keluarga, tanam durian hujung minggu"


class Round27Tests(unittest.TestCase):
    def _run_live(self, *args, **kwargs):
        return _qa.QaRerunRegressionTests()._run_live(*args, **kwargs)

    def test_zh_rent_reply_drops_shoplots_before_step_4(self):
        report = self._run_live(
            [{"text": "文冬有出租吗？"}],
            intent="buyer_search",
            reply=ZH_BAD,
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("Prime Spot", reply)
        self.assertNotIn("Bentong Prima", reply)
        self.assertNotIn("店面出租", reply)
        self.assertIn("哪一类", reply)
        self.assertTrue(reply.endswith("？") or reply.endswith("?"), reply)
        self.assertIn("tenant", report["turns"][0].get("labels") or [])

    def test_price_and_budget_phrases_lock_buyer_and_hand_over(self):
        buyers = (
            "Land in Bentong, agricultural, budget RM500k",
            "Got any cheap land in Bentong ah?",
            "tanah murah di Bentong",
            "harga tanah di Bentong",
            "House price in Bentong?",
        )
        for text in buyers:
            self.assertEqual(category_evidence(text), "buyer", text)
        self.assertNotEqual(category_evidence("Saya ada tanah, harga berapa boleh jual?"), "buyer")
        self.assertIn(category_evidence("Saya ada tanah, harga berapa boleh jual?"), {None, "seller"})
        self.assertIsNone(category_evidence("our house price"))
        self.assertNotEqual(category_evidence("我的地价格多少可以卖？"), "buyer")
        self.assertIn(category_evidence("我的地价格多少可以卖？"), {None, "seller"})
        bare = (
            "any land available in Bentong?",
            "ada tanah di Raub?",
            MS_NO_TOWN,
        )
        for text in bare:
            self.assertIsNone(category_evidence(text), text)

        report = self._run_live(
            [{"text": "Land in Bentong, agricultural, budget RM500k"}],
            intent="buyer_search",
            reply="Here are matching listings: Bentong agricultural land, RM500,000. What is your budget?",
        )
        turn = report["turns"][0]
        self.assertEqual((turn.get("lead_fields") or {}).get("category"), "buyer")
        self.assertIn("buyer", turn.get("labels") or [])
        self.assertTrue(turn["handover"]["fired"], turn.get("reply"))
        self.assertIn("assigned agent will contact you", (turn.get("reply") or "").lower())
        self.assertNotIn("matching listings", (turn.get("reply") or "").lower())

        ambiguous = self._run_live(
            [{"text": "any land available in Bentong?"}],
            intent="buyer_search",
            reply="Here are matching listings: Bentong land.",
        )
        fields = ambiguous["turns"][0].get("lead_fields") or {}
        self.assertNotEqual(str(fields.get("category") or "").upper(), "BUYER")
        self.assertIn("buy or to rent", (ambiguous["turns"][0].get("reply") or "").lower())

        malay = self._run_live([{"text": MS_NO_TOWN}], intent="buyer_search", reply="STUB")
        self.assertIn("membeli atau menyewa", (malay["turns"][0].get("reply") or "").lower())

    def test_tenant_free_question_keeps_a_short_answer_then_the_step(self):
        report = self._run_live(
            [
                {"text": "Any houses for rent in Bentong?"},
                {"text": "For myself"},
                {"text": "Is it near a school?"},
            ],
            intent="tenant",
            reply="The team can confirm nearby schools. What is the tenant's nationality?",
        )
        reply = report["turns"][2].get("reply") or ""
        self.assertIn("school", reply.lower(), reply)
        self.assertIn("personal name", reply.lower(), reply)
        self.assertEqual(reply.count("?") + reply.count("？"), 1, reply)
        self.assertNotIn("budget", reply.lower())

        canned = self._run_live(
            [
                {"text": "Any houses for rent in Bentong?"},
                {"text": "For myself"},
                {"text": "Is it near a school?"},
            ],
            intent="tenant",
            reply="What is your preferred monthly rental budget?",
        )
        canned_reply = canned["turns"][2].get("reply") or ""
        self.assertIn("Good question", canned_reply)
        self.assertIn("personal name", canned_reply.lower(), canned_reply)
        self.assertNotIn("budget", canned_reply.lower())

    def test_card_turns_reask_a_pending_question_only_once(self):
        report = self._run_live(
            [
                {"text": LEASE},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious property consultant"},
                {"text": "", "images": 1, "vision_text": "Business card showing the staff number ending 4931"},
            ],
            intent="buyer_search",
            reply="Thanks, I can see the business card. I have noted the contact details.",
        )
        questions = []
        for turn in report["turns"][1:]:
            reply = turn.get("reply") or ""
            self.assertIn("business card", reply.lower(), reply)
            if "?" in reply or "？" in reply:
                questions.append(reply)
        asked = {}
        for reply in questions:
            question = reply.split("details.", 1)[-1].strip()
            asked[question] = asked.get(question, 0) + 1
        self.assertTrue(asked, questions)
        self.assertTrue(all(count <= 2 for count in asked.values()), asked)


if __name__ == "__main__":
    unittest.main()
