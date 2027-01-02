"""Round 19: CRM category follows the locked persona, and 131026 reports a processor reason."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests import test_qa_rerun_regressions as _qa


class Round19CrmPersonaTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_s08_photo_handover_keeps_buyer_on_lead_fields_and_labels(self):
        report = self._run_live(
            [
                {"text": "Hi, I'm a buyer"},
                {"text": "Can I send you a photo?"},
                {"text": "sure"},
                {"text": "", "images": 1, "vision_text": "FOR RENT 出租 shop"},
                {"text": "Hi"},
            ],
            intent="buyer_search",
            reply="STUB",
        )
        photo = report["turns"][3]
        follow = report["turns"][4]
        self.assertTrue(photo["handover"]["fired"])
        self.assertEqual(photo["lead_fields"].get("category"), "buyer")
        self.assertEqual(follow["lead_fields"].get("category"), "buyer")
        self.assertIn("buyer", photo.get("labels") or [])
        self.assertNotIn("tenant", photo.get("labels") or [])
        self.assertNotIn("tenant", follow.get("labels") or [])

    def test_131026_turn_records_processor_status_and_reason(self):
        report = self._run_live(
            [
                {"text": "Hi, looking for a house to rent in Bentong"},
                {"role": "meta_error_131026", "text": ""},
            ],
            intent="tenant_search",
        )
        turn = report["turns"][1]
        self.assertEqual(turn.get("reply") or "", "")
        self.assertTrue(turn.get("processor_status"))
        self.assertEqual(turn.get("processor_reason"), "outbound_blocked_131026")


if __name__ == "__main__":
    unittest.main()
