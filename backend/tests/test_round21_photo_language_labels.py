"""Round 21: second photo ack, symmetric language guard, and persona labels."""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from app.services.conversation_processor import finalize_customer_reply
from tests import test_qa_rerun_regressions as _qa

_PHOTO_ACK = {
    "en": "Thanks, we've received your photo and the team is already looking into it.",
    "ms": "Terima kasih, kami sudah menerima gambar anda dan pasukan kami sedang melihatnya.",
    "zh": "谢谢，我们已经收到您的照片，团队正在查看。",
}
_VISION = "FOR RENT 出租 shop"


class Round21PhotoLanguageLabelTests(unittest.TestCase):
    _run_live = _qa.QaRerunRegressionTests._run_live

    def _s08(self, opening, photo_ask, ready, follow="Hi"):
        return self._run_live(
            [
                {"text": opening},
                {"text": photo_ask},
                {"text": ready},
                {"text": "", "images": 1, "vision_text": _VISION},
                {"text": "", "images": 1, "vision_text": _VISION},
                {"text": follow},
            ],
            intent="buyer_search",
            reply="STUB",
        )

    def _assert_second_image(self, report, language, persona="buyer"):
        first_photo = report["turns"][3]
        second = report["turns"][4]
        later = report["turns"][5]
        ack = _PHOTO_ACK[language]
        self.assertTrue(first_photo["handover"]["fired"])
        self.assertIn(ack, second.get("reply") or "")
        self.assertNotIn("您的预算是多少？", second.get("reply") or "")
        self.assertNotIn("?", second.get("reply") or "")
        self.assertNotIn("？", second.get("reply") or "")
        if language == "en":
            self.assertNotRegex(second.get("reply") or "", r"[\u4e00-\u9fff]")
            self.assertNotIn("bajet", (second.get("reply") or "").lower())
        elif language == "ms":
            self.assertNotRegex(second.get("reply") or "", r"[\u4e00-\u9fff]")
            self.assertNotIn("What is your budget?", second.get("reply") or "")
        else:
            self.assertRegex(second.get("reply") or "", r"[\u4e00-\u9fff]")
            self.assertNotIn("What is your budget?", second.get("reply") or "")
        self.assertEqual(second["lead_fields"].get("category"), persona)
        self.assertIn(persona, later.get("labels") or [])
        self.assertEqual(later["lead_fields"].get("category"), persona)
        self.assertNotIn("seller", later.get("labels") or [])
        self.assertNotIn("tenant", later.get("labels") or [])

    def test_s08_en_second_image_keeps_photo_ack_and_buyer_label(self):
        report = self._s08(
            "Hi, I'm a buyer",
            "Can I send you a photo?",
            "sure",
        )
        self._assert_second_image(report, "en")
        first_photo = report["turns"][3].get("reply") or ""
        self.assertNotIn("您的预算是多少？", first_photo)
        self.assertNotRegex(first_photo, r"[\u4e00-\u9fff]")

    def test_s08_ms_second_image_keeps_photo_ack_in_malay(self):
        report = self._s08(
            "Hai, saya pembeli",
            "Boleh saya hantar gambar?",
            "boleh",
            follow="Hai",
        )
        self._assert_second_image(report, "ms")

    def test_s08_zh_second_image_keeps_photo_ack_in_chinese(self):
        report = self._s08(
            "你好，我是买家",
            "我可以发照片吗？",
            "好的",
            follow="你好",
        )
        self._assert_second_image(report, "zh")

    def test_zh_budget_template_in_an_english_chat_is_swapped(self):
        swapped = finalize_customer_reply(
            "您的预算是多少？",
            {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Personal buyer",
        )
        self.assertEqual(swapped, "What is your budget?")
        self.assertNotIn("预算", swapped)

    def test_ms_budget_template_in_an_english_chat_is_swapped(self):
        swapped = finalize_customer_reply(
            "Berapakah bajet anda?",
            {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Personal buyer",
        )
        self.assertEqual(swapped, "What is your budget?")
        self.assertNotIn("bajet", swapped.lower())

    def test_english_budget_template_in_a_malay_chat_is_swapped(self):
        swapped = finalize_customer_reply(
            "What is your budget?",
            {"language": "ms", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Saya pembeli",
        )
        self.assertEqual(swapped, "Berapakah bajet anda?")

    def test_malay_office_hours_question_does_not_flip_language_to_english(self):
        from app.services.system_prompts import resolve_customer_language

        session = {"language": "ms"}
        self.assertEqual(
            resolve_customer_language(session, "Pukul berapa pejabat buka?", ""),
            "ms",
        )
        kept = finalize_customer_reply(
            "Pejabat dibuka Isnin hingga Jumaat, 9 pagi hingga 6 petang.",
            {"language": "ms", "handover_event_fired": True, "collected_data": {"customer_category": "buyer"}},
            turn_text="Pukul berapa pejabat buka?",
        )
        self.assertIn("Pejabat dibuka", kept)
        self.assertNotIn("What type of property", kept)

    def test_english_reply_keeps_a_chinese_place_name_and_price(self):
        reply = "The 文冬 Bentong listing is RM800,000."
        kept = finalize_customer_reply(
            reply,
            {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Any listing in Bentong?",
        )
        self.assertEqual(kept, reply)
        self.assertIn("文冬 Bentong", kept)
        self.assertIn("RM800,000", kept)

    def test_malay_free_answer_without_marker_words_is_kept(self):
        reply = "Rumah itu ada tiga bilik dan dekat dengan pekan."
        kept = finalize_customer_reply(
            reply,
            {"language": "ms", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Saya pembeli",
        )
        self.assertEqual(kept, reply)
        self.assertNotIn("Berapakah bajet anda?", kept)

    def test_fully_chinese_free_text_in_an_english_chat_uses_the_english_fallback(self):
        replaced = finalize_customer_reply(
            "这块地还在，价格要等团队核对后才能告诉您。",
            {"language": "en", "collected_data": {"customer_category": "buyer", "location": "Bentong"}},
            turn_text="Is the land still available?",
        )
        self.assertNotRegex(replaced, r"[\u4e00-\u9fff]")
        self.assertTrue(replaced.strip())
        self.assertNotEqual(replaced, "这块地还在，价格要等团队核对后才能告诉您。")

    def test_sign_chinese_does_not_change_an_english_photo_ack(self):
        kept = finalize_customer_reply(
            _PHOTO_ACK["en"],
            {
                "language": "en",
                "photo_no_match": True,
                "photo_handover_conversation_id": 8000001,
                "collected_data": {"customer_category": "buyer"},
            },
            turn_text="[Customer sent a photo.] [Photo shows: FOR RENT 出租 shop]",
        )
        self.assertIn(_PHOTO_ACK["en"], kept)
        self.assertNotIn("预算", kept)


if __name__ == "__main__":
    unittest.main()
