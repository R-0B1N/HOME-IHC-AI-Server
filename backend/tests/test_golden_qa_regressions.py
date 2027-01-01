"""Golden live-path checks for QA behaviours verified in PR55-PR59.

The conversation LLM is stubbed. Question choice must come from the intake
state machine, so a later change cannot silently undo an earlier fix.
"""

import os
import sys
import unittest

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from tests.test_qa_rerun_regressions import QaRerunRegressionTests
from app.services.conversation_processor import suppress_repeated_questions


class GoldenQaRegressionTests(unittest.TestCase):
    _run_live = QaRerunRegressionTests._run_live
    def test_outgoing_validator_drops_a_filled_or_just_asked_question(self):
        session = {
            "language": "en",
            "previous_asked_field": "budget",
            "last_asked_field": "budget",
            "collected_data": {
                "customer_category": "buyer",
                "location": "Bentong",
                "property_type": "Land",
                "budget": "RM800,000",
            },
        }
        cleaned = suppress_repeated_questions(
            "Thanks, I have noted that. What is your budget? Which area are you looking in?",
            session,
        )
        self.assertNotIn("What is your budget", cleaned)
        self.assertNotIn("Which area", cleaned)

    def test_golden_s01_budget_is_not_reasked(self):
        report = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
            {"text": "From KL"},
            {"text": "No name card"},
            {"text": "Looking for durian land in Bentong for weekend farming"},
            {"text": "Around RM 800k"},
        ], intent="buyer_search", reply="STUB listing reply for Bentong durian land.")
        replies = [(turn.get("reply") or "").lower() for turn in report["turns"]]
        self.assertNotIn("assigned agent will contact you", replies[0])
        answered_at = next(index for index, turn in enumerate(report["turns"]) if "800" in str((turn.get("lead_fields") or {}).get("budget") or ""))
        later = replies[answered_at + 1:]
        self.assertFalse(any("what is your budget" in reply or "budget yet" in reply for reply in later))
        self.assertTrue(report["turns"][6]["handover"]["fired"])
        self.assertIn("800", str(report["turns"][6]["lead_fields"].get("budget") or ""))

    def test_golden_s03_tenant_order(self):
        report = self._run_live([
            {"text": "Hi, looking for a house to rent in Bentong"},
            {"text": "Residential, for my family"},
            {"text": "For myself, personal name"},
        ], intent="tenant_search", reply="STUB What is your monthly rental budget? How many beds?")
        first = (report["turns"][0].get("reply") or "").lower()
        second = (report["turns"][1].get("reply") or "").lower()
        self.assertNotIn("monthly rental budget", first)
        self.assertNotIn("bed", second)
        self.assertNotIn("bath", second)
        joined = " ".join((turn.get("reply") or "").lower() for turn in report["turns"])
        self.assertIn("personal name or a company", joined)
        self.assertFalse(report["turns"][0]["handover"]["fired"])
        self.assertEqual(report["turns"][0]["lead_fields"].get("category"), "tenant")

    def test_golden_s04_owner_then_rent(self):
        report = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
            {"text": "1,600 sq ft ground floor, asking RM2,500 a month, available from February"},
        ], intent="seller_intake", reply="STUB Which street or landmark is the shoplot on?")
        replies = [(turn.get("reply") or "").lower() for turn in report["turns"]]
        self.assertIn("property owner", replies[0])
        self.assertTrue(any("rent do you expect" in reply for reply in replies))
        self.assertFalse(any("street or landmark" in reply for reply in replies))
        self.assertTrue(report["turns"][4]["handover"]["fired"])
        self.assertEqual(report["turns"][4]["lead_fields"].get("expected_rent"), "RM2,500")

    def test_golden_s05_greeting_town_and_budget(self):
        report = self._run_live([
            {"text": "Hi, I'm an agent, my buyer is looking for land in Raub"},
            {"text": "Agricultural land, about 10 acres, budget RM1.5 mil, investment"},
            {"text": "QA Agent, from Test Realty, REN 00000"},
            {"text": "Company name"},
        ], intent="agent_inquiry", reply="STUB We have land in Temerloh.")
        first = report["turns"][0].get("reply") or ""
        self.assertNotIn("temerloh", first.lower())
        self.assertNotIn("budget", (report["turns"][3].get("reply") or "").lower())
        greeting = self._run_live([{"text": "Hi"}], intent="general")
        card = greeting["turns"][0].get("reply") or ""
        self.assertTrue(card.startswith("Good day") or "Irene Leong" in card)
        self.assertIn("https://my.mecard.my/1733211127", card)

    def test_golden_s07_resolve_resumes_intake(self):
        report = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
            {"role": "agent", "text": "Hi, this is Irene's colleague, I'll help you from here"},
            {"role": "resolve", "text": ""},
            {"text": "Hi again, still interested in Bentong land"},
        ], intent="buyer_search", reply="STUB The assigned agent will contact you as soon as possible.")
        reply = report["turns"][4].get("reply") or ""
        self.assertNotEqual(reply, "The assigned agent will contact you as soon as possible.")
        self.assertTrue(reply.strip())
        self.assertNotIn("assigned agent will contact you", reply.lower())

    def test_golden_s08_first_turn_does_not_hand_over(self):
        report = self._run_live([
            {"text": "Hi, I'm a buyer"},
            {"text": "Can I send you a photo?"},
        ], intent="buyer_search", reply="STUB The assigned agent will contact you as soon as possible.")
        first = report["turns"][0]
        self.assertFalse(first["handover"]["fired"])
        self.assertNotIn("assigned agent will contact you", (first.get("reply") or "").lower())
        self.assertNotIn("handover_initiated", first.get("labels") or [])
        self.assertFalse((first.get("reply") or "").upper().startswith("SIMULATED"))
        self.assertIn("which area", (first.get("reply") or "").lower())
        self.assertIn("please send the photo", (report["turns"][1].get("reply") or "").lower())

    def test_sanitizer_keeps_the_name_card_url(self):
        from app.services.conversation_processor import sanitize_customer_reply
        from app.services.system_prompts import get_multilingual_greeting

        greeting = get_multilingual_greeting("en", "QA")
        cleaned = sanitize_customer_reply(greeting, {"assigned_agent_name": "Ahmad Faiz"})
        self.assertIn("https://my.mecard.my/1733211127", cleaned)
        self.assertTrue(cleaned.startswith("Good day") or "Irene Leong" in cleaned)

    def test_golden_s09_ms_office_hours_after_handover(self):
        report = self._run_live([
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
            {"text": "Bajet dalam RM500 ribu"},
            {"text": "Pukul berapa pejabat buka?"},
        ], intent="buyer_search", reply="STUB")
        reply = report["turns"][3].get("reply") or ""
        self.assertIn("Pejabat dibuka", reply)
        self.assertNotIn("assigned agent will contact you", reply.lower())

    def test_golden_s09_zh_listing_examples_and_english_request(self):
        report = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            {"text": "预算大约五十万令吉"},
            {"text": "Sorry, can we continue in English please?"},
        ], intent="buyer_search", reply="STUB")
        second = report["turns"][1].get("reply") or ""
        self.assertTrue(second.strip())
        from app.services.qualification_questions import _buyer_steps
        location_q = next(step["zh"] for step in _buyer_steps() if step["key"] == "location")
        self.assertIn("例如", location_q)
        self.assertNotIn("链接", second)
        self.assertNotIn("截图", second)
        self.assertTrue("预算" in second or "STUB" in second)
        fourth = report["turns"][3].get("reply") or ""
        self.assertIn("We can continue in English", fourth)
        self.assertIn("assigned agent will contact you", fourth.lower())

    def test_golden_s10_fresh_start_after_resolve(self):
        report = self._run_live([
            {"text": "Hi, I want to talk to a real person please"},
            {"text": "Hello?"},
            {"role": "resolve", "text": ""},
            {"text": "Hi, back again"},
        ], intent="general", reply="STUB")
        reply = report["turns"][3].get("reply") or ""
        self.assertTrue(reply.strip())
        self.assertNotIn("assigned agent will contact you", reply.lower())

    def test_empty_model_reply_still_sends_text(self):
        report = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
        ], intent="buyer_search", reply="")
        self.assertTrue((report["turns"][0].get("reply") or "").strip())

    def _assert_signed_line_only_after_handover(self, report):
        fired = False
        signed = "the assigned agent will contact you as soon as possible."
        for turn in report["turns"]:
            if turn.get("role") in {"resolve", "reopen", "agent", "human", "staff"}:
                if turn.get("role") == "resolve":
                    fired = False
                continue
            if (turn.get("handover") or {}).get("fired"):
                fired = True
            reply = (turn.get("reply") or "").strip().lower()
            if reply == signed or reply.endswith(signed):
                self.assertTrue(fired, "signed handover line sent without a handover event")

    def test_golden_s05_agent_stays_agent_and_hands_over_to_irene(self):
        def intent(prompt="", **_kwargs):
            text = (prompt or "").lower()
            if "agricultural land" in text or "rm1.5" in text:
                return "seller_intake"
            if "agent" in text or "test realty" in text or "company name" in text or "viewing" in text:
                return "agent_inquiry"
            return "agent_inquiry"

        report = self._run_live([
            {"text": "Hi, I'm an agent, my buyer is looking for land in Raub"},
            {"text": "Agricultural land, about 10 acres, budget RM1.5 mil, investment"},
            {"text": "QA Agent, from Test Realty, REN 00000"},
            {"text": "Company name"},
            {"text": "Yes please, and can we arrange viewing?"},
        ], intent=intent, reply="STUB")
        self.assertIn("agency name", (report["turns"][0].get("reply") or "").lower())
        self.assertEqual(report["turns"][0]["lead_fields"].get("category"), "agent")
        self.assertEqual(report["turns"][1]["lead_fields"].get("category"), "agent")
        self.assertNotEqual(report["turns"][1].get("labels"), [])
        self.assertIn("agent", report["turns"][1].get("labels") or [])
        self.assertNotIn("assigned agent will contact you", (report["turns"][1].get("reply") or "").lower())
        self.assertFalse(report["turns"][1]["handover"]["fired"])
        budget = str(report["turns"][1]["lead_fields"].get("budget") or report["turns"][2]["lead_fields"].get("budget") or "")
        self.assertIn("1,500,000", budget.replace(" ", ""))
        last = report["turns"][4]
        self.assertTrue(last["handover"]["fired"])
        self.assertEqual(last.get("reply"), "The assigned agent will contact you as soon as possible.")
        self.assertIn("agent", last.get("labels") or [])
        self._assert_signed_line_only_after_handover(report)

    def test_golden_s09_ms_zh_turn2_keeps_town_examples(self):
        malay = self._run_live([
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
        ], intent="buyer_search", reply="STUB")
        second_ms = (malay["turns"][1].get("reply") or "")
        self.assertEqual(malay["turns"][1]["lead_fields"].get("location"), "Bentong")
        self.assertNotIn("kawasan mana", second_ms.lower())
        chinese = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
        ], intent="buyer_search", reply="STUB")
        second_zh = chinese["turns"][1].get("reply") or ""
        self.assertEqual(chinese["turns"][1]["lead_fields"].get("location"), "Bentong")
        self.assertNotIn("哪个地区", second_zh)

    def test_golden_s04_owner_answer_asks_the_next_question(self):
        report = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
        ], intent="seller_intake", reply="STUB")
        reply = (report["turns"][3].get("reply") or "").lower()
        previous = (report["turns"][2].get("reply") or "").lower()
        if "available to rent" in previous:
            self.assertNotIn("available to rent", reply)
        elif "rent do you expect" in previous:
            self.assertNotIn("rent do you expect", reply)

    def test_golden_s01_name_is_not_location_and_decline_is_not_budget(self):
        report = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
            {"text": "From KL"},
            {"text": "No name card"},
        ], intent="buyer_search", reply="STUB")
        self.assertNotEqual(report["turns"][2]["lead_fields"].get("location"), "Jason")
        self.assertFalse(report["turns"][4]["lead_fields"].get("budget"))

    def test_golden_s08_photo_invite_says_the_next_step(self):
        report = self._run_live([
            {"text": "Hi, I'm a buyer"},
            {"text": "Can I send you a photo?"},
            {"text": "sure"},
        ], intent="buyer_search", reply="STUB")
        second = (report["turns"][1].get("reply") or "").lower()
        third = (report["turns"][2].get("reply") or "").lower()
        self.assertIn("once i receive it", second)
        self.assertIn("matches one of our listings", second)
        self.assertIn("whenever you're ready", third)

    def test_golden_round11_does_not_reask_a_filled_or_just_asked_field(self):
        buyer = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
        ], intent="buyer_search", reply="STUB")
        self.assertEqual(buyer["turns"][0]["lead_fields"].get("location"), "Bentong")
        second = (buyer["turns"][1].get("reply") or "").lower()
        self.assertNotIn("which area", second)
        self.assertNotIn("bentong, temerloh", second)

        chinese = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
        ], intent="buyer_search", reply="STUB")
        zh = chinese["turns"][1].get("reply") or ""
        self.assertEqual(chinese["turns"][1]["lead_fields"].get("location"), "Bentong")
        self.assertNotIn("哪个地区", zh)
        self.assertNotIn("例如文冬", zh)

        malay = self._run_live([
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
        ], intent="buyer_search", reply="STUB")
        ms = (malay["turns"][1].get("reply") or "").lower()
        self.assertEqual(malay["turns"][1]["lead_fields"].get("location"), "Bentong")
        self.assertNotIn("kawasan mana", ms)

        budget = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
            {"text": "From KL"},
            {"text": "No name card"},
        ], intent="buyer_search", reply="STUB")
        fourth = (budget["turns"][3].get("reply") or "").lower()
        fifth = (budget["turns"][4].get("reply") or "").lower()
        if "budget" in fourth:
            self.assertNotIn("what is your budget", fifth)

        landlord = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
        ], intent="seller_intake", reply="STUB")
        third = (landlord["turns"][2].get("reply") or "").lower()
        fourth_l = (landlord["turns"][3].get("reply") or "").lower()
        if "available to rent" in third:
            self.assertNotIn("available to rent", fourth_l)

        agent = self._run_live([
            {"text": "Hi, I'm an agent, my buyer is looking for land in Raub"},
            {"text": "Agricultural land, about 10 acres, budget RM1.5 mil, investment"},
            {"text": "QA Agent, from Test Realty, REN 00000"},
            {"text": "Company name"},
        ], intent="agent_inquiry", reply="I am representing Home IHC.")
        fields = agent["turns"][2]["lead_fields"]
        self.assertIn("Test Realty", str(fields.get("agency") or ""))
        self.assertEqual(str(fields.get("ren") or ""), "00000")
        self.assertNotIn("representing home ihc", (agent["turns"][3].get("reply") or "").lower())

        unknown = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
        ], intent="buyer_search", reply="STUB")
        area = (unknown["turns"][0].get("reply") or "")
        self.assertIsNone(unknown["turns"][0]["lead_fields"].get("location"))
        self.assertIn("Bentong", area)
        self.assertIn("Raub", area)

        filler = self._run_live([
            {"text": "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement.\n\nOur requirements are:\n\n- Land size: Approximately 300 acres (preferably one contiguous parcel).\n- Location: Anywhere in Malaysia.\n- Land category: Agricultural.\n- Rental: Negotiable."},
            {"text": "", "images": 1, "vision_text": "Business card: fictitious lessee company"},
            {"text": "ok"},
        ], intent="buyer_search", reply="I am happy to assist you.")
        self.assertNotIn("happy to assist you", (filler["turns"][2].get("reply") or "").lower())

    def _assert_intake_reply_closes(self, report, customer_text):
        signed = "the assigned agent will contact you as soon as possible."
        for turn in report["turns"]:
            if turn.get("role") not in {None, "customer"}:
                continue
            reply = (turn.get("reply") or "").strip()
            low = reply.lower()
            self.assertTrue(reply, "intake reply was empty")
            if (turn.get("handover") or {}).get("fired") or signed in low:
                continue
            if "?" in (turn.get("text") or "") or "？" in (turn.get("text") or ""):
                continue
            self.assertNotEqual(low, "thanks, i have noted that.")
            self.assertFalse(low.endswith("thanks, i have noted that.") and "?" in reply)
            self.assertTrue("?" in reply or "？" in reply, reply)

    def test_golden_round12_dead_ends_listings_filler_and_events(self):
        buyer = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
            {"text": "From KL"},
            {"text": "No name card"},
            {"text": "Looking for durian land in Bentong for weekend farming"},
        ], intent="buyer_search", reply="STUB listing reply for Bentong durian land.")
        fifth = (buyer["turns"][4].get("reply") or "")
        sixth = (buyer["turns"][5].get("reply") or "")
        self.assertNotEqual(fifth.strip().lower(), "thanks, i have noted that.")
        self.assertTrue("?" in fifth)
        self.assertNotIn("Thanks, I have noted that.", sixth)

        landlord = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
        ], intent="seller_intake", reply="STUB")
        fourth = (landlord["turns"][3].get("reply") or "")
        self.assertNotEqual(fourth.strip().lower(), "thanks, i have noted that.")
        self.assertTrue("?" in fourth)
        self.assertNotIn("available to rent", fourth.lower())

        agent = self._run_live([
            {"text": "Hi, I'm an agent, my buyer is looking for land in Raub"},
            {"text": "Agricultural land, about 10 acres, budget RM1.5 mil, investment"},
            {"text": "QA Agent, from Test Realty, REN 00000"},
            {"text": "Company name"},
        ], intent="agent_inquiry", reply="I am representing Home IHC.")
        third = agent["turns"][2]
        fourth_a = (agent["turns"][3].get("reply") or "")
        self.assertTrue(
            (third.get("handover") or {}).get("fired")
            or "?" in (third.get("reply") or "")
            or "assigned agent" in (third.get("reply") or "").lower()
        )
        self.assertNotEqual(fourth_a.strip().lower(), "thanks, i have noted that.")
        self.assertNotIn("representing home ihc", fourth_a.lower())

        chinese = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
        ], intent="buyer_search", reply="STUB Bentong land listing")
        zh = chinese["turns"][1].get("reply") or ""
        self.assertTrue("Bentong" in zh or "文冬" in zh or "匹配" in zh)
        self.assertNotIn("链接", zh)
        self.assertIn("预算", zh)

        malay = self._run_live([
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
        ], intent="buyer_search", reply="STUB Bentong land listing")
        ms = malay["turns"][1].get("reply") or ""
        self.assertTrue("Bentong" in ms or "hartanah" in ms.lower())
        self.assertNotIn("pautan", ms.lower())
        self.assertIn("bajet", ms.lower())

        filler = self._run_live([
            {"text": "Hi, good day.\n\nWe are currently sourcing agricultural / plantation land for a serious long-term leasing requirement."},
            {"text": "ok"},
        ], intent="buyer_search", reply="What lease term do you need? I would be happy to assist you with your inquiry.")
        second = filler["turns"][1].get("reply") or ""
        self.assertNotIn("happy to assist", second.lower())
        self.assertLessEqual(len(second), 300)

        from app.services.photo_quality import apply_style_contract
        cleaned = apply_style_contract(
            "The land is in Bentong. I'd be happy to help. I am glad to assist with the next step.",
            first_contact=False,
        )
        self.assertNotIn("happy to help", cleaned.lower())
        self.assertNotIn("glad to assist", cleaned.lower())
        self.assertIn("Bentong", cleaned)

        suppressed = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
        ], intent="buyer_search", reply="Which area are you looking in?")
        events = " ".join(str(item) for turn in suppressed["turns"] for item in (turn.get("events") or []))
        self.assertIn("question_suppressed", events)

    def test_golden_round13_category_lock_listings_opening_and_signed_line(self):
        def seller_intent(prompt="", **_kwargs):
            return "seller_intake"

        buyer = self._run_live([
            {"text": "Hi, I saw your listing on BentongLand"},
            {"text": "Personal buyer"},
            {"text": "Jason"},
        ], intent=seller_intent, reply="The assigned agent will contact you as soon as possible.")
        self.assertEqual(buyer["turns"][1]["lead_fields"].get("category"), "buyer")
        for turn in buyer["turns"]:
            reply = (turn.get("reply") or "").lower()
            if "assigned agent will contact you" in reply:
                self.assertTrue(turn["handover"]["fired"])

        def agent_intent(prompt="", **_kwargs):
            text = (prompt or "").lower()
            if "sell" in text or "father" in text or "bentong" in text:
                return "agent_inquiry"
            return "seller_intake"

        seller = self._run_live([
            {"text": "Hi saya QA"},
            {"text": "Can help to selle my father's house at bentong ?"},
            {"text": "I am the owner"},
        ], intent=agent_intent, reply="The assigned agent will contact you as soon as possible.")
        self.assertEqual(seller["turns"][1]["lead_fields"].get("category"), "seller")
        for turn in seller["turns"]:
            reply = (turn.get("reply") or "").lower()
            if "assigned agent will contact you" in reply:
                self.assertTrue(turn["handover"]["fired"])

        again = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
            {"text": "Still looking in Bentong"},
        ], intent=seller_intent, reply="The assigned agent will contact you as soon as possible.")
        self.assertEqual(again["turns"][1]["lead_fields"].get("category"), "buyer")
        self.assertNotIn("assigned agent will contact you", (again["turns"][2].get("reply") or "").lower())

        malay = self._run_live([
            {"text": "Hi saya Ali"},
            {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
        ], intent="buyer_search", reply="Ada beberapa tanah di Bentong.")
        ms = malay["turns"][1].get("reply") or ""
        self.assertIn("Bentong", ms)
        self.assertIn("bajet", ms.lower())
        self.assertEqual(ms.count("?"), 1)

        chinese = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
        ], intent="buyer_search", reply="文冬有几块农业地。")
        zh = chinese["turns"][1].get("reply") or ""
        self.assertTrue("文冬" in zh or "Bentong" in zh or "农业" in zh)
        self.assertIn("预算", zh)
        self.assertEqual(zh.count("？") + zh.count("?"), 1)

        opening = self._run_live([{"text": "Hi"}], intent="general")
        card = opening["turns"][0].get("reply") or ""
        self.assertTrue(card.startswith("Good day") or "Irene Leong" in card or card.startswith("您好"))
        self.assertIn("https://my.mecard.my/1733211127", card)
        self.assertFalse(card.startswith("https://"))
        self.assertNotIn("1733211127). I have several", card)

        landlord = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
        ], intent="seller_intake", reply="STUB")
        second = landlord["turns"][1].get("reply") or ""
        fourth = landlord["turns"][3].get("reply") or ""
        self.assertNotEqual(fourth.strip(), second.strip())
        self.assertNotIn("What rent do you expect per month?", fourth)

        canned = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
        ], intent="buyer_search", reply="The assigned agent will contact you as soon as possible.")
        self.assertNotIn("assigned agent will contact you", (canned["turns"][0].get("reply") or "").lower())
        self.assertFalse(canned["turns"][0]["handover"]["fired"])
        self.assertTrue((canned["turns"][0].get("reply") or "").strip())
        self.assertNotIn("How can I help you with the property?", canned["turns"][0].get("reply") or "")

    def test_golden_round14_listings_fallback_opening_and_rent(self):
        listing = {
            "id": "bentong-rubber-9",
            "title": "9-acre rubber land in Bentong",
            "city": "Bentong",
            "land_area_acres": 9,
            "property_type_sub": "Rubber land",
            "asking_price_myr": 900000,
            "property_category": ["Agricultural"],
        }
        for _run in range(3):
            malay = self._run_live([
                {"text": "Hi saya Ali"},
                {"text": "Saya nak beli tanah di Bentong, boleh bagi info?"},
            ], intent="buyer_search", reply="Saya ada beberapa pilihan tanah pertanian di Bentong. Untuk kegunaan apa?", search_results=[listing])
            ms = malay["turns"][1].get("reply") or ""
            self.assertIn("9", ms)
            self.assertIn("RM900,000", ms)
            self.assertNotIn("9-acre rubber land", ms)
            self.assertIn("bajet", ms.lower())
            self.assertEqual(ms.count("?"), 1)
            self.assertNotIn("kegunaan", ms.lower())

            chinese = self._run_live([
                {"text": "你好"},
                {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            ], intent="buyer_search", reply="文冬有一块9英亩橡胶地。您要橡胶地还是其他类型？", search_results=[listing])
            zh = chinese["turns"][1].get("reply") or ""
            self.assertIn("9", zh)
            self.assertIn("RM900,000", zh)
            self.assertIn("文冬", zh)
            self.assertNotIn("9-acre rubber land", zh)
            self.assertIn("预算", zh)
            self.assertEqual(zh.count("?") + zh.count("？"), 1)
            self.assertNotIn("其他类型", zh)

        empty = self._run_live([
            {"text": "Hi, looking for land in Bentong"},
            {"text": "Personal buyer"},
            {"role": "resolve", "text": ""},
            {"text": "Hi again, still interested in Bentong land"},
        ], intent="buyer_search", reply="")
        last = empty["turns"][-1]
        self.assertEqual(last["lead_fields"].get("location"), "Bentong")
        self.assertNotIn("which area", (last.get("reply") or "").lower())
        self.assertIn("budget", (last.get("reply") or "").lower())

        opening = self._run_live([
            {"text": "Hi, good day. We are sourcing agricultural land for lease, about 300 acres, anywhere in Malaysia, rental negotiable."},
        ], intent="buyer_search", reply="Thanks for the details. I will review my current listings and get back to you.")
        first = opening["turns"][0].get("reply") or ""
        self.assertNotIn("i will review", first.lower())
        self.assertTrue("?" in first or "？" in first)

        landlord = self._run_live([
            {"text": "Hi, I have a shoplot in Bentong I want to rent out"},
            {"text": "Commercial, Bentong town"},
            {"text": "QA Landlord"},
            {"text": "Yes I am the registered owner"},
        ], intent="seller_intake", reply="STUB")
        fourth = landlord["turns"][3].get("reply") or ""
        self.assertNotIn("What rent do you expect per month?", fourth)
        self.assertNotIn("Could you share the monthly rent you hope to get?", fourth)
        self.assertIn("RM X,XXX", fourth)
        self.assertFalse(landlord["turns"][3]["handover"]["fired"])

    def test_golden_s02_s09_s10_handover_lines(self):
        seller = self._run_live([
            {"text": "Hi saya QA"},
            {"text": "Can help to selle my father's house at bentong ?"},
            {"text": "Location: Bentong. Property type: Double storey house. Selling price: Estimated RM600,000."},
        ], intent="seller_intake", reply="STUB")
        self.assertTrue(seller["turns"][2]["handover"]["fired"])
        self.assertEqual(seller["turns"][2].get("reply"), "The assigned agent will contact you as soon as possible.")
        chinese = self._run_live([
            {"text": "你好"},
            {"text": "我想在文冬买农业地，可以介绍一下吗？"},
            {"text": "预算大约五十万令吉"},
        ], intent="buyer_search", reply="STUB")
        self.assertTrue(chinese["turns"][2]["handover"]["fired"])
        self.assertIn("buyer", chinese["turns"][2]["labels"])
        human = self._run_live([
            {"text": "Hi, I want to talk to a real person please"},
        ], intent="general", reply="STUB")
        self.assertTrue(human["turns"][0]["handover"]["fired"] or "assigned agent" in (human["turns"][0].get("reply") or "").lower())


if __name__ == "__main__":
    unittest.main()
