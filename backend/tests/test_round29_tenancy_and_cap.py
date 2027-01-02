"""Round 29: ms/zh tenancy answers, side-question sentences, and the ask cap."""

import json
import os
import sys
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

LEASE = (
    "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\n"
    "Our requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n"
    "- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."
)
CARD_UTILITIES = (
    "Thanks, I can see the business card. I have noted the contact details. "
    "Which utilities do you need? For example TNB or solar electricity, or JBA water."
)
MS_LISTING = (
    "Rumah teres setingkat di Taman Chengal, Bera ini terletak di kawasan perumahan yang matang."
)


def run_copied_session(turns, *, intent="tenant", reply="STUB"):
    """Simulator path with copy-on-save sessions, the same persistence Redis uses."""
    from app.services.conversation_simulator import MemoryRedis, run_scenario

    sessions = {}

    def get_session(phone):
        data = sessions.get(phone)
        if data is None:
            return {"collected_data": {}, "state": "INIT"}
        return json.loads(json.dumps(data))

    def save_session(phone, data):
        sessions[phone] = json.loads(json.dumps(data))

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
         patch("app.services.agent_logic.find_matching_property", return_value=None), \
         patch("app.services.agent_logic.search_properties", return_value=[]), \
         patch("app.services.agent_logic.generate_conversational_response", return_value={
             "response": reply,
             "intent": "general",
             "extracted_data": {},
         }), \
         patch("app.services.conversation_processor.classify_turn_intent", side_effect=intent_fn), \
         patch("app.services.conversation_processor.extract_property_search_criteria", return_value={}), \
         patch("app.services.conversation_processor.search_properties", return_value=[]), \
         patch("app.services.conversation_processor.get_or_create_customer", return_value=customer), \
         patch("app.services.lead_handover.get_active_agents_and_employees", return_value=[]):
        os.environ.pop("CHATWOOT_WEBHOOK_SECRET", None)
        report = run_scenario({"name": "live", "turns": turns}, redis_client=MemoryRedis())
    saved = next(iter(sessions.values()), {})
    return report, saved


class Round29Tests(unittest.TestCase):
    def test_combined_tenancy_answer_sets_both_fields_in_each_language(self):
        cases = (
            ("Any houses for rent in Bentong?", "For myself, personal name", "nationality"),
            ("Ada rumah untuk disewa di Bentong?", "Untuk diri sendiri, nama peribadi", "kewarganegaraan"),
            ("文冬有房子出租吗？", "我自己，个人名义", "国籍"),
        )
        for opener, answer, nationality in cases:
            report, saved = run_copied_session(
                [{"text": opener}, {"text": answer}],
                intent="tenant",
                reply="STUB",
            )
            answers = ((saved.get("collected_data") or {}).get("tenant_answers") or {})
            self.assertTrue(answers.get("renting_for"), (answer, answers))
            self.assertTrue(answers.get("tenancy_entity"), (answer, answers))
            reply = report["turns"][1].get("reply") or ""
            self.assertIn(nationality, reply.lower(), reply)
            self.assertNotIn("personal name or a company", reply.lower())
            self.assertNotIn("nama peribadi atau nama syarikat", reply.lower())
            self.assertNotIn("个人名义，还是公司名义", reply)

    def test_malay_side_question_drops_an_unrelated_listing_sentence(self):
        report, _saved = run_copied_session(
            [
                {"text": "Ada rumah untuk disewa di Bentong?"},
                {"text": "Untuk diri sendiri, nama peribadi"},
                {"text": "Adakah ia dekat sekolah?"},
            ],
            intent="tenant",
            reply=MS_LISTING + " Apakah kewarganegaraan penyewa?",
        )
        reply = report["turns"][2].get("reply") or ""
        self.assertNotIn("Taman Chengal", reply)
        self.assertNotIn("Bera", reply)
        self.assertNotIn("Rumah teres", reply)
        self.assertIn("sahkan", reply.lower(), reply)

    def test_s06_card_turns_ask_utilities_at_most_twice(self):
        report, saved = run_copied_session(
            [
                {"text": LEASE},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
                {"text": "", "images": 1, "vision_text": "Business card: fictitious property consultant"},
                {"text": "", "images": 1, "vision_text": "Business card showing a staff contact"},
            ],
            intent="buyer_search",
            reply=CARD_UTILITIES,
        )
        asks = [
            turn.get("reply") or ""
            for turn in report["turns"]
            if "utilities" in (turn.get("reply") or "").lower()
        ]
        self.assertLessEqual(len(asks), 2, asks)
        self.assertGreaterEqual(int((saved.get("question_ask_counts") or {}).get("utilities") or 0), 1)


if __name__ == "__main__":
    unittest.main()
