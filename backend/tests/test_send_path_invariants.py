"""Replay QA's messy live replies through the real simulator send path."""

import os
import random
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests import test_qa_rerun_regressions as _qa

LISTING = {
    "id": "bentong-rubber-9",
    "title": "9-acre rubber land in Bentong",
    "city": "Bentong",
    "acres": 9,
    "land_area_acres": 9,
    "property_type_sub": "Rubber land",
    "asking_price_myr": 900000,
    "price": 900000,
    "property_category": ["Agricultural"],
}
DURIAN = {
    "id": "tras-durian",
    "title": "9.7 ac Bentong Jln Tras Durian Land For Sale",
    "city": "Bentong",
    "acres": 9.7,
    "property_type_sub": "Durian Land",
    "price": 3540500,
    "property_category": ["Agricultural"],
}
OTHER = {
    "id": "makmur",
    "title": "10 ac Bentong hillside development land",
    "city": "Bentong",
    "acres": 10,
    "property_type_sub": "Development Land",
    "price": 2000000,
    "property_category": ["Agricultural"],
}

BAD_REPLIES = (
    "",
    "Thanks, I have noted that.",
    "https://my.mecard.my/1733211127). I have several listings.",
    "Adakah anda pemilik hartanah, atau anda mewakili pemilik?",
    "Pejabat dibuka Isnin hingga Jumaat, 9 pagi hingga 6 petang. Where is the property located?",
    "Here are a few options. What is your budget? Which area are you looking in?",
)


class SendPathInvariantTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def _assert_invariants(self, reply, *, language="en", allow_greeting=False):
        text = reply or ""
        self.assertTrue(text.strip(), "reply must be non-empty")
        self.assertFalse(text.startswith("https://"), text)
        self.assertFalse(text.startswith("mecard.my/"), text)
        self.assertLessEqual(text.count("?") + text.count("？"), 1, text)
        if language == "ms":
            self.assertNotRegex(text, r"\bWhere is the property located\?")
            self.assertNotRegex(text, r"\bWhat is your budget\?")
        if language == "zh":
            self.assertNotIn("What is your budget?", text)
        if "assigned agent will contact you" in text.lower():
            self.fail("signed line left without a checked handover event")
        if allow_greeting:
            self.assertIn("https://my.mecard.my/1733211127", text)
            self.assertIn("Irene Leong", text)

    def test_replay_opening_promise_cut_restores_the_name_card(self):
        report = self._run_live(
            [{"text": "Hi"}],
            intent="general",
            reply="I'm Irene Leong, a Senior Property Agent (https://my.mecard.my/1733211127). I have several listings.",
        )
        reply = report["turns"][0].get("reply") or ""
        self._assert_invariants(reply, allow_greeting=True)
        self.assertTrue(reply.startswith("Good day") or "Irene Leong" in reply)

    def test_replay_ms_buyer_is_not_asked_the_seller_owner_question(self):
        report = self._run_live(
            [
                {"text": "Hi saya Ali"},
                {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
            ],
            intent="seller_intake",
            reply="Adakah anda pemilik hartanah, atau anda mewakili pemilik?",
            search_results=[LISTING],
        )
        second = report["turns"][1]
        self.assertEqual(second["lead_fields"].get("category"), "buyer")
        reply = second.get("reply") or ""
        self.assertNotIn("pemilik hartanah", reply.lower())
        self.assertIn("bajet", reply.lower())
        self._assert_invariants(reply, language="ms")

    def test_replay_zh_listing_keeps_numbers_and_asks_budget_once(self):
        report = self._run_live(
            [
                {"text": "你好"},
                {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            ],
            intent="buyer_search",
            reply="文冬有一块9英亩橡胶地。您要橡胶地还是其他类型？",
            search_results=[LISTING],
        )
        reply = report["turns"][1].get("reply") or ""
        self.assertIn("9", reply)
        self.assertIn("RM900,000", reply)
        self.assertIn("预算", reply)
        self.assertNotIn("rubber land", reply.lower())
        self._assert_invariants(reply, language="zh")

    def test_replay_empty_model_reply_still_sends_the_next_question(self):
        report = self._run_live(
            [
                {"text": "Hi, looking for land in Bentong"},
                {"text": "Personal buyer"},
            ],
            intent="buyer_search",
            reply="",
        )
        for turn in report["turns"]:
            self._assert_invariants(turn.get("reply") or "")
        from app.services.conversation_processor import finalize_customer_reply

        fixed = finalize_customer_reply("", {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}})
        self.assertTrue(fixed.strip())
        self.assertNotIn("which area", fixed.lower())

    def test_replay_office_hours_does_not_append_an_english_question(self):
        report = self._run_live(
            [
                {"text": "Hi saya Ali"},
                {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
                {"text": "Bajet dalam RM500 ribu"},
                {"text": "Pukul berapa pejabat buka?"},
            ],
            intent="buyer_search",
            reply="Pejabat dibuka Isnin hingga Jumaat, 9 pagi hingga 6 petang. Where is the property located?",
            search_results=[LISTING],
        )
        reply = report["turns"][3].get("reply") or ""
        self.assertIn("6 petang", reply)
        self.assertNotIn("Where is the property located?", reply)
        self._assert_invariants(reply, language="ms")

    def test_replay_photo_sure_does_not_append_a_type_question(self):
        report = self._run_live(
            [
                {"text": "Hi, I'm a buyer"},
                {"text": "Can I send you a photo?"},
                {"text": "sure"},
            ],
            intent="buyer_search",
            reply="Great, please go ahead and send it whenever you're ready. What type of property are you looking for?",
        )
        reply = report["turns"][2].get("reply") or ""
        self.assertNotIn("What type of property", reply)
        self.assertNotIn("Residential, commercial", reply)
        self._assert_invariants(reply)

    def test_durian_request_ranks_the_durian_listing_from_search(self):
        report = self._run_live(
            [
                {"text": "Hi, I saw your listing on BentongLand"},
                {"text": "Personal buyer"},
                {"text": "Jason"},
                {"text": "From KL"},
                {"text": "No name card"},
                {"text": "Looking for durian land in Bentong for weekend farming"},
            ],
            intent="buyer_search",
            reply="We have land in Bentong.",
            search_results=[OTHER, DURIAN],
        )
        reply = report["turns"][5].get("reply") or ""
        self.assertIn("9.7", reply)
        self.assertNotIn("hillside", reply.lower())

    def test_random_stub_replies_keep_the_send_invariants(self):
        scenarios = [
            ("en", [{"text": "Hi, I'm a buyer"}, {"text": "Looking for land in Bentong, any info?"}]),
            ("ms", [{"text": "Hi saya Ali"}, {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"}]),
            ("zh", [{"text": "你好"}, {"text": "我想在文冬买农业地，可以介绍一下吗？"}]),
        ]
        rng = random.Random(15)
        for language, turns in scenarios:
            for _run in range(5):
                report = self._run_live(
                    turns,
                    intent="buyer_search",
                    reply=rng.choice(BAD_REPLIES),
                    search_results=[LISTING, OTHER],
                )
                for turn in report["turns"]:
                    reply = turn.get("reply") or ""
                    if turn.get("index") == 1 and turns[0]["text"].lower() in {"hi", "你好"} or str(turns[0]["text"]).lower().startswith("hi"):
                        if turn.get("index") == 1:
                            self.assertTrue(reply.strip())
                            continue
                    self._assert_invariants(reply, language=language)
                    if "assigned agent will contact you" in reply.lower():
                        self.assertTrue(turn["handover"]["fired"])


if __name__ == "__main__":
    unittest.main()
