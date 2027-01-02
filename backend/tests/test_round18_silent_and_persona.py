"""Round 18: silent simulator turns and the all-category persona lock."""

import os
import sys
import unittest
from unittest.mock import patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests import test_qa_rerun_regressions as _qa
from app.services.agent_logic import _lock_explicit_persona, _restore_held_category
from app.services.role_contract import category_evidence


S03 = [
    {"text": "Hi, looking for a house to rent in Bentong"},
    {"text": "Residential, for my family"},
    {"text": "For myself, personal name"},
    {"text": "Name is QA Tenant, Malaysian, engineer"},
    {"text": "Move in January, 1 year, 4 pax"},
    {"text": "Budget RM1500"},
    {"text": "Yes please proceed"},
]

S07 = [
    {"text": "Hi, looking for land in Bentong"},
    {"text": "Personal buyer"},
    {"text": "Jason"},
    {"text": "From KL"},
    {"text": "No name card"},
    {"text": "Looking for durian land in Bentong"},
    {"text": "Around RM 800k"},
]


class Round18SilentAndPersonaTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def test_outbound_block_is_reported_instead_of_a_silent_success(self):
        with patch("app.services.conversation_processor.is_outbound_blocked", return_value=True):
            report = self._run_live(S03[:2], intent="tenant_search", reply="STUB")
        for turn in report["turns"]:
            self.assertEqual(turn.get("reply") or "", "")
            self.assertEqual(turn.get("processor_status"), "skipped")
            self.assertEqual(turn.get("processor_reason"), "outbound_blocked")
            self.assertEqual(turn.get("skip_reason"), "outbound_blocked")
            events = turn.get("events") or []
            self.assertTrue(any(
                isinstance(item, dict) and item.get("event") == "sim_turn_silent"
                and item.get("reason") == "outbound_blocked"
                for item in events
            ))

    def test_s03_repeats_on_a_fresh_run_are_not_silent(self):
        for _ in range(3):
            report = self._run_live(S03, intent="tenant_search", reply="")
            for turn in report["turns"]:
                self.assertTrue((turn.get("reply") or "").strip(), turn)
                self.assertFalse(any(
                    isinstance(item, dict) and item.get("event") == "sim_turn_silent"
                    for item in (turn.get("events") or [])
                ))

    def test_personal_buyer_holds_against_every_other_label(self):
        phrases = (
            ("Personal buyer", "en"),
            ("Pembeli peribadi", "ms"),
            ("个人买家", "zh"),
        )
        labels = ("tenant_search", "seller_intake", "agent_inquiry", "landlord")
        for phrase, _language in phrases:
            self.assertEqual(category_evidence(phrase), "buyer", phrase)
            for label in labels:
                session = {"collected_data": {}, "persona_locked": "buyer", "current_agent": "BUYER"}
                collected = session["collected_data"]
                collected["customer_category"] = "tenant" if "tenant" in label else "seller"
                _lock_explicit_persona(session, collected, "Jason", None)
                _restore_held_category(session, collected, "Jason")
                self.assertEqual(session.get("persona_locked"), "buyer", (phrase, label))
                self.assertEqual(collected.get("customer_category"), "buyer", (phrase, label))

                report = self._run_live(
                    [{"text": "Hi, looking for land in Bentong"}, {"text": phrase}, {"text": "Jason"}],
                    intent=label,
                    reply="",
                )
                buyer_turn = report["turns"][1]
                later = report["turns"][2]
                self.assertEqual(buyer_turn["lead_fields"].get("category"), "buyer", (phrase, label))
                self.assertEqual(later["lead_fields"].get("category"), "buyer", (phrase, label))
                self.assertNotIn("rental budget", (later.get("reply") or "").lower())
                self.assertNotIn("land size", (later.get("reply") or "").lower())

    def test_rule_table_evidence_can_switch_a_locked_buyer(self):
        session = {"collected_data": {"customer_category": "buyer"}, "persona_locked": "buyer"}
        collected = session["collected_data"]
        _lock_explicit_persona(session, collected, "I want to rent a house", None)
        self.assertEqual(session.get("persona_locked"), "tenant")
        session = {"collected_data": {"customer_category": "buyer"}, "persona_locked": "buyer"}
        collected = session["collected_data"]
        _lock_explicit_persona(session, collected, "I want to rent out my shop", None)
        self.assertEqual(session.get("persona_locked"), "landlord")


if __name__ == "__main__":
    unittest.main()
