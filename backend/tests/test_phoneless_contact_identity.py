"""Phone-less Chatwoot contacts: merge, alerts, bypass, acknowledgement, reset, transcripts, sync."""

import asyncio
import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi import Request

from app.services.contact_identity import (
    alert_phone_label,
    customer_id_from_chatwoot_contact,
    graph_customer_destination,
    meta_destination_fields,
    transcript_phone_label,
)
from app.services.contact_merge import (
    adopt_phone_identity,
    handle_contact_updated,
    session_ids_for_reset,
)
from app.services.conversation_processor import ConversationQueueProcessor
from app.services.lead_handover import LeadHandoverService

BSUID = "MY.ABCDEFGH123456"
E164 = "+60123456789"


class Row:
    def __init__(self, id, **kwargs):
        self.id = id
        self.contact_name = kwargs.get("contact_name")
        self.email = kwargs.get("email")
        self.country = kwargs.get("country")
        self.language = kwargs.get("language")
        self.conversation_ids = list(kwargs.get("conversation_ids") or [])
        self.order_ids = dict(kwargs.get("order_ids") or {})
        self.relationships = list(kwargs.get("relationships") or [])
        self.last_interaction = kwargs.get("last_interaction")
        self.metadata_json = dict(kwargs.get("metadata_json") or {})


class Child:
    def __init__(self, customer_id):
        self.customer_id = customer_id


class MemoryStore:
    def __init__(self, rows=None, children=None):
        self.customers = {row.id: row for row in (rows or [])}
        self.children = list(children or [])
        self.committed = False
        self.rolled_back = False
        self.repoints = []

    def get(self, customer_id):
        if customer_id in (None, ""):
            return None
        return self.customers.get(str(customer_id))

    def all_customers(self):
        return list(self.customers.values())

    def insert(self, **fields):
        row = Row(**fields)
        self.customers[row.id] = row
        return row

    def save(self, row):
        self.customers[row.id] = row

    def repoint(self, old_id, new_id):
        self.repoints.append((str(old_id), str(new_id)))
        for child in self.children:
            if child.customer_id == old_id:
                child.customer_id = new_id

    def delete(self, row):
        self.customers.pop(row.id, None)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class DictSessions:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get_raw(self, customer_id):
        return self.data.get(f"session:{customer_id}")

    def set_raw(self, customer_id, payload):
        self.data[f"session:{customer_id}"] = dict(payload)

    def delete(self, customer_id):
        self.data.pop(f"session:{customer_id}", None)


class MergeTests(unittest.TestCase):
    def test_cw_only_rekeys_children_session_and_clears_phone_missing(self):
        child = Child("cw:141")
        store = MemoryStore(
            rows=[Row(
                "cw:141",
                contact_name="Aina",
                conversation_ids=[9],
                metadata_json={
                    "phone_missing": True,
                    "chatwoot_contact_id": 141,
                    "manual_bypass_ai": True,
                    "lead_temp": "Hot",
                    "intent_category": "tenant",
                    "photo_no_match": True,
                },
            )],
            children=[child],
        )
        sessions = DictSessions({"session:cw:141": {"state": "QUALIFY", "collected_data": {"budget": "1"}}})
        result = adopt_phone_identity(
            141, E164, contact_name="Aina", conversation_id=9,
            whatsapp_username="aina.land", store=store, sessions=sessions,
        )
        self.assertEqual(result["action"], "merged")
        self.assertEqual(result["customer_id"], E164)
        self.assertNotIn("cw:141", store.customers)
        survivor = store.customers[E164]
        self.assertFalse(survivor.metadata_json["phone_missing"])
        self.assertTrue(survivor.metadata_json["manual_bypass_ai"])
        self.assertEqual(survivor.metadata_json["lead_temp"], "Hot")
        self.assertEqual(survivor.metadata_json["intent_category"], "tenant")
        self.assertTrue(survivor.metadata_json["photo_no_match"])
        self.assertEqual(survivor.metadata_json["whatsapp_username"], "aina.land")
        self.assertEqual(survivor.conversation_ids, [9])
        self.assertEqual(child.customer_id, E164)
        self.assertEqual(store.repoints, [("cw:141", E164)])
        self.assertNotIn("session:cw:141", sessions.data)
        self.assertEqual(sessions.data["session:" + E164]["state"], "QUALIFY")
        self.assertNotIn("like", str(store.repoints).lower())

    def test_both_rows_merge_into_e164_and_keep_hotter_flags(self):
        order = Child("cw:141")
        phone_child = Child(E164)
        store = MemoryStore(
            rows=[
                Row(
                    "cw:141",
                    contact_name="Aina",
                    conversation_ids=[9, 10],
                    metadata_json={
                        "phone_missing": True,
                        "chatwoot_contact_id": 141,
                        "manual_bypass_ai": True,
                        "handover_completed": True,
                        "lead_temp": "Hot",
                        "collected_data": {"budget": "from-cw"},
                    },
                ),
                Row(
                    E164,
                    contact_name="Aina Phone",
                    conversation_ids=[3],
                    metadata_json={
                        "phone_missing": False,
                        "lead_temp": "Warm",
                        "manual_bypass_ai": False,
                        "collected_data": {"location": "Bentong"},
                    },
                ),
            ],
            children=[order, phone_child],
        )
        sessions = DictSessions({
            "session:cw:141": {"state": "CW", "keep": "old"},
            "session:" + E164: {"state": "PHONE", "extra": "new"},
        })
        result = adopt_phone_identity(141, "60123456789", store=store, sessions=sessions)
        self.assertEqual(result["action"], "merged")
        self.assertEqual(list(store.customers), [E164])
        survivor = store.customers[E164]
        self.assertEqual(survivor.conversation_ids, [3, 9, 10])
        self.assertTrue(survivor.metadata_json["manual_bypass_ai"])
        self.assertTrue(survivor.metadata_json["handover_completed"])
        self.assertEqual(survivor.metadata_json["lead_temp"], "Hot")
        self.assertEqual(survivor.metadata_json["collected_data"]["location"], "Bentong")
        self.assertEqual(survivor.metadata_json["collected_data"]["budget"], "from-cw")
        self.assertFalse(survivor.metadata_json["phone_missing"])
        self.assertEqual(order.customer_id, E164)
        self.assertEqual(phone_child.customer_id, E164)
        moved = sessions.data["session:" + E164]
        self.assertEqual(moved["state"], "PHONE")
        self.assertEqual(moved["keep"], "old")
        self.assertNotIn("session:cw:141", sessions.data)

    def test_different_e164_is_not_deleted(self):
        other = "+60111111111"
        store = MemoryStore(rows=[
            Row("cw:141", contact_name="Aina", metadata_json={"chatwoot_contact_id": 141, "phone_missing": True}),
            Row(other, contact_name="Other", metadata_json={"chatwoot_contact_id": 141}),
        ])
        adopt_phone_identity(141, E164, store=store, sessions=DictSessions())
        self.assertIn(other, store.customers)
        self.assertIn(E164, store.customers)
        self.assertNotIn("cw:141", store.customers)

    def test_contact_updated_adopts_phone_and_sets_bypass(self):
        store = MemoryStore(rows=[
            Row("cw:141", contact_name="Aina", metadata_json={"phone_missing": True, "chatwoot_contact_id": 141}),
        ])
        result = handle_contact_updated({
            "id": 141,
            "name": "Aina",
            "phone_number": E164,
            "custom_attributes": {"bypass_ai": True},
            "additional_attributes": {"social_profiles": {"whatsapp": "aina.land"}},
        }, store=store, sessions=DictSessions())
        self.assertEqual(result["adopt"]["customer_id"], E164)
        self.assertEqual(result["bypass"]["customer_id"], E164)
        row = store.customers[E164]
        self.assertTrue(row.metadata_json["manual_bypass_ai"])
        self.assertTrue(row.metadata_json["bypass_ai"])
        self.assertFalse(row.metadata_json["phone_missing"])
        self.assertNotIn("cw:141", store.customers)

    def test_bypass_without_phone_uses_cw_id(self):
        store = MemoryStore()
        result = handle_contact_updated({
            "id": 141,
            "name": "Aina",
            "phone_number": None,
            "identifier": BSUID,
            "custom_attributes": {"bypass_ai": True},
        }, store=store, sessions=DictSessions())
        self.assertIsNone(result["adopt"])
        self.assertEqual(result["bypass"]["customer_id"], "cw:141")
        row = store.customers["cw:141"]
        self.assertTrue(row.metadata_json["manual_bypass_ai"])
        self.assertTrue(row.metadata_json["phone_missing"])
        self.assertEqual(list(store.customers), ["cw:141"])


class InboundAdoptTests(unittest.TestCase):
    def _processor(self):
        return ConversationQueueProcessor(redis_client=MagicMock(), session_factory=MagicMock)

    def test_next_inbound_with_phone_adopts_by_contact_id(self):
        sender = {
            "id": 141,
            "name": "Aina",
            "phone_number": E164,
            "additional_attributes": {"social_whatsapp_user_name": "aina.land"},
        }
        messages = [{
            "sender": sender,
            "inbox": {"id": 4},
            "conversation": {
                "id": 9,
                "inbox_id": 4,
                "contact_inbox": {"source_id": BSUID},
                "meta": {"sender": sender},
            },
        }]
        customer = MagicMock()
        customer.id = E164
        customer.metadata_json = {}
        with patch("app.services.conversation_processor.adopt_phone_identity", return_value={"action": "merged", "customer_id": E164}) as adopt, \
             patch("app.services.conversation_processor.update_customer_by_exact_id", return_value=customer) as exact, \
             patch("app.services.conversation_processor.get_or_create_customer") as create:
            _cust, _bypass, phone, _name, meta = self._processor().resolve_customer(9, sender, messages, None)
        self.assertEqual(adopt.call_args.kwargs["contact_id"], 141)
        self.assertEqual(adopt.call_args.kwargs["phone"], E164)
        exact.assert_called()
        create.assert_not_called()
        self.assertEqual(phone, E164)
        self.assertFalse(meta["phone_missing"])
        self.assertEqual(meta["whatsapp_username"], "aina.land")

    def test_phoneless_inbound_does_not_adopt(self):
        sender = {"id": 141, "name": "Aina", "phone_number": None, "identifier": BSUID}
        messages = [{
            "sender": sender,
            "inbox": {"id": 4},
            "conversation": {
                "id": 9,
                "inbox_id": 4,
                "contact_inbox": {"source_id": BSUID},
                "meta": {"sender": sender},
            },
        }]
        customer = MagicMock()
        customer.id = "cw:141"
        customer.metadata_json = {"phone_missing": True}
        with patch("app.services.conversation_processor.adopt_phone_identity") as adopt, \
             patch("app.services.conversation_processor.get_or_create_customer", return_value=customer) as create:
            _cust, _bypass, phone, _name, meta = self._processor().resolve_customer(9, sender, messages, None)
        adopt.assert_not_called()
        self.assertEqual(create.call_args.kwargs["phone_number"], "cw:141")
        self.assertEqual(phone, "cw:141")
        self.assertTrue(meta["phone_missing"])


class AlertDestinationTests(unittest.TestCase):
    def test_labels_and_graph_destination_reject_synthetic_ids(self):
        self.assertEqual(alert_phone_label("cw:12345678", "aina.land"), "aina.land")
        self.assertEqual(alert_phone_label("cw:12345678"), "no number")
        self.assertEqual(alert_phone_label(BSUID), "no number")
        self.assertEqual(alert_phone_label(None, None), "no number")
        self.assertEqual(alert_phone_label(E164), E164)
        self.assertEqual(alert_phone_label("", empty_label="N/A (Admin Simulation)"), "N/A (Admin Simulation)")
        self.assertIsNone(graph_customer_destination("cw:12345678"))
        self.assertIsNone(graph_customer_destination(BSUID))
        self.assertEqual(graph_customer_destination(E164), E164)
        self.assertEqual(meta_destination_fields("cw:12345678"), {})
        self.assertEqual(meta_destination_fields(BSUID), {"recipient": BSUID})
        self.assertNotIn("to", meta_destination_fields("cw:12345678"))

    def test_template_send_does_not_post_a_cw_id(self):
        from app.services.chatwoot import send_whatsapp_template
        with patch("app.services.chatwoot.resolve_whatsapp_phone_number_id", return_value=("key", "123")), \
             patch("app.services.chatwoot.requests.post") as posted:
            skipped = send_whatsapp_template(4, "cw:12345678", "new_lead_alert_utility", ["a"])
        posted.assert_not_called()
        self.assertEqual(skipped.get("skipped"), "not_a_destination")

    def test_hot_lead_template_uses_username_and_does_not_message_cw_id(self):
        templates = []
        contacts = []

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.1"}]}

        service = LeadHandoverService(
            get_active_agents_func=lambda: [],
            send_template_func=_template,
            send_contact_func=lambda **kwargs: contacts.append(kwargs),
            send_private_note_func=MagicMock(),
            apply_label_func=MagicMock(),
            set_priority_func=MagicMock(),
            update_status_func=MagicMock(),
            session_factory=lambda: (_ for _ in ()).throw(RuntimeError("no db")),
            default_fallback_admins=[],
        )
        service.dispatch(
            conversation_id=9,
            customer_name="Aina",
            customer_phone="cw:12345678",
            whatsapp_username="aina.land",
            intent="BUYER",
            location="Nowhere",
            property_type="Nope",
            conversation_summary="Phone-less lead",
            db=None,
        )
        self.assertTrue(templates)
        self.assertEqual(templates[0]["parameters"][1], "aina.land")
        self.assertNotIn("cw:12345678", templates[0]["parameters"])
        self.assertEqual(contacts, [])

        templates.clear()
        service.dispatch(
            conversation_id=10,
            customer_name="Aina",
            customer_phone="cw:12345678",
            intent="BUYER",
            location="Nowhere",
            property_type="Nope",
            conversation_summary="Phone-less lead",
            db=None,
        )
        self.assertEqual(templates[0]["parameters"][1], "no number")


class CommandAndSyncTests(unittest.TestCase):
    def _webhook(self, payload):
        from app.api.webhooks import chatwoot_webhook
        raw = json.dumps(payload).encode("utf-8")
        mock_req = MagicMock(spec=Request)

        async def get_body():
            return raw

        mock_req.body = get_body
        mock_req.headers = {}
        return asyncio.run(chatwoot_webhook(mock_req))

    def test_acknowledgement_without_phone_does_not_use_the_name_as_fk(self):
        payload = {
            "event": "message_created",
            "private": True,
            "content": "/acknowledgement",
            "conversation": {
                "id": 9,
                "meta": {"sender": {
                    "id": 141,
                    "name": "Aina",
                    "phone_number": None,
                    "identifier": BSUID,
                }},
            },
        }
        created = {}

        class FakeForm:
            def __init__(self, **kwargs):
                created.update(kwargs)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        with patch("app.db.models.SessionLocal", return_value=db), \
             patch("app.db.models.AcknowledgementForm", FakeForm), \
             patch("app.services.viewing_service.get_next_form_number", return_value="0191"), \
             patch("app.services.acknowledgement.generate_viewing_acknowledgement", return_value={
                 "docx_path": "/tmp/missing.docx", "pdf_path": None, "form_no": "0191",
             }), \
             patch("app.services.chatwoot.send_private_note") as note, \
             patch("app.services.chatwoot.send_message_with_attachment"):
            resp = self._webhook(payload)
        self.assertEqual(resp.get("command"), "/acknowledgement")
        self.assertIsNone(created.get("customer_id"))
        body = note.call_args[0][1]
        self.assertIn("Aina (no number)", body)
        self.assertNotIn("()", body)

    def test_reset_clears_cw_session_from_sender_id(self):
        payload = {
            "event": "message_created",
            "private": True,
            "content": "/reset",
            "conversation": {
                "id": 9,
                "meta": {"sender": {"id": 141, "name": "Aina", "phone_number": None, "identifier": BSUID}},
            },
        }
        self.assertIn("cw:141", session_ids_for_reset(payload["conversation"], ""))
        with patch("app.api.webhooks.redis_client") as redis_client, \
             patch("app.services.session_manager.SessionManager.reset_session") as reset, \
             patch("app.db.models.SessionLocal", side_effect=RuntimeError("no db")), \
             patch("app.services.chatwoot.send_private_note"), \
             patch("app.services.chatwoot.get_conversation_details", return_value={}):
            redis_client.set.return_value = True
            resp = self._webhook(payload)
        self.assertEqual(resp.get("command"), "/reset")
        reset.assert_any_call("cw:141")

    def test_transcript_label_uses_username_not_bsuid_or_cw_id(self):
        sender = {
            "phone_number": None,
            "identifier": BSUID,
            "additional_attributes": {"social_whatsapp_user_name": "aina.land"},
        }
        self.assertEqual(transcript_phone_label(sender, customer_id="cw:141"), "aina.land")
        self.assertEqual(
            transcript_phone_label({"phone_number": None, "identifier": BSUID}, customer_id="cw:141"),
            "no number",
        )
        self.assertEqual(transcript_phone_label({"phone_number": E164}, customer_id="cw:141"), E164)

    def test_contact_sync_keys_phoneless_rows_as_cw_id(self):
        self.assertIsNone(customer_id_from_chatwoot_contact({
            "phone_number": None,
            "identifier": BSUID,
        }))
        self.assertEqual(customer_id_from_chatwoot_contact({
            "id": 141,
            "phone_number": None,
            "identifier": None,
            "contact_inboxes": [{"source_id": BSUID}],
            "additional_attributes": {"social_whatsapp_user_name": "aina.land"},
        }), "cw:141")
        self.assertEqual(customer_id_from_chatwoot_contact({
            "id": 9,
            "phone_number": None,
            "identifier": BSUID,
            "contact_inboxes": [{"source_id": "60123456789"}],
        }), E164)

        from app.api.customers import sync_chatwoot
        contacts = [
            {
                "id": 141,
                "name": "Aina",
                "phone_number": None,
                "identifier": BSUID,
                "contact_inboxes": [{"source_id": BSUID}],
                "additional_attributes": {"social_whatsapp_user_name": "aina.land"},
            },
            {
                "id": 9,
                "name": "Has Phone",
                "phone_number": E164,
                "identifier": BSUID,
            },
        ]
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        db.query.return_value.count.return_value = 2
        with patch("app.services.chatwoot.get_all_contacts", side_effect=[contacts, []]):
            sync_chatwoot(db)
        added = [call.args[0] for call in db.add.call_args_list]
        ids = {row.id for row in added}
        self.assertEqual(ids, {"cw:141", E164})
        phoneless = next(row for row in added if row.id == "cw:141")
        self.assertTrue(phoneless.metadata_json["phone_missing"])
        self.assertEqual(phoneless.metadata_json["whatsapp_username"], "aina.land")
        self.assertNotIn(BSUID, ids)


class SqlRepointTests(unittest.TestCase):
    def test_repoint_uses_equality_not_like(self):
        from app.services.contact_merge import SqlCustomerStore
        log = []

        class Query:
            def __init__(self, model):
                self.model = model

            def filter(self, expr):
                log.append(str(expr).lower())
                return self

            def update(self, values, synchronize_session=False):
                log.append(str(values))
                return 1

        db = MagicMock()
        db.query.side_effect = lambda model: Query(model)
        SqlCustomerStore(db).repoint("cw:141", E164)
        self.assertTrue(log)
        self.assertFalse(any("like" in item for item in log))


if __name__ == "__main__":
    unittest.main()
