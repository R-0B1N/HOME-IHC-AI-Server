"""Round 28: side questions, question-ask cap, and zh rent opener."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests import test_qa_rerun_regressions as _qa

LEASE = (
    "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
    "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
    "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
)
UTILITIES = "Which utilities do you need?"


class Round28Tests(unittest.TestCase):
    def _run_live(self, *args, **kwargs):
        return _qa.QaRerunRegressionTests()._run_live(*args, **kwargs)

    def test_side_question_does_not_fill_entity_and_reasks_the_pending_step(self):
        report = self._run_live(
            [
                {"text": "Any houses for rent in Bentong?"},
                {"text": "Is it near a school?"},
                {"text": "For myself, personal name"},
            ],
            intent="tenant",
            reply="The school is nearby. What is the tenant's nationality?",
        )
        first = report["turns"][0].get("reply") or ""
        self.assertTrue(
            "personal name" in first.lower() or "yourself" in first.lower(),
            first,
        )
        school = report["turns"][1]
        school_reply = school.get("reply") or ""
        fields = school.get("lead_fields") or {}
        self.assertFalse(fields.get("entity"), fields)
        self.assertNotIn("nationality", school_reply.lower(), school_reply)
        pending = "personal name" if "personal name" in first.lower() else "yourself"
        self.assertIn(pending, school_reply.lower(), school_reply)
        self.assertIn("school", school_reply.lower(), school_reply)

        answered = report["turns"][2]
        answered_fields = answered.get("lead_fields") or {}
        entity = str(answered_fields.get("entity") or "").lower()
        self.assertIn("personal", entity, answered_fields)
        background = answered_fields.get("background") or {}
        self.assertFalse(background.get("nationality"), background)
        self.assertIn("nationality", (answered.get("reply") or "").lower(), answered.get("reply"))

    def test_utilities_question_is_asked_at_most_twice(self):
        report = self._run_live(
            [
                {"text": LEASE},
                {"text": "", "images": 1, "vision_text": "Photo of a vacant agricultural parcel"},
                {"text": "", "images": 1, "vision_text": "Photo of a dirt road beside the parcel"},
                {"text": "", "images": 1, "vision_text": "Photo of a boundary marker"},
            ],
            intent="buyer_search",
            reply=UTILITIES + " For example TNB or solar electricity, or JBA water.",
        )
        asks = [
            turn.get("reply") or ""
            for turn in report["turns"]
            if UTILITIES.lower() in (turn.get("reply") or "").lower()
        ]
        self.assertLessEqual(len(asks), 2, asks)

        cards = self._run_live(
            [
                {"text": LEASE},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious property consultant"},
                {"text": "", "images": 1, "vision_text": "Business card showing a staff contact"},
            ],
            intent="buyer_search",
            reply="Thanks, I can see the business card. I have noted the contact details.",
        )
        card_asks = [
            turn.get("reply") or ""
            for turn in cards["turns"]
            if UTILITIES.lower() in (turn.get("reply") or "").lower()
        ]
        self.assertLessEqual(len(card_asks), 2, card_asks)

    def test_zh_rent_first_turn_has_no_canned_side_question_ack(self):
        report = self._run_live(
            [{"text": "文冬有出租吗？"}],
            intent="buyer_search",
            reply="目前在文冬有房子出租。",
        )
        reply = report["turns"][0].get("reply") or ""
        self.assertNotIn("这个问题很好", reply)
        self.assertTrue(reply.strip(), reply)


if __name__ == "__main__":
    unittest.main()
