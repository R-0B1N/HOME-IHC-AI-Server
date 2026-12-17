"""General Pool membership, and who photo no-match and 131026 actually text.

The pool is every active, approved, untagged admin. Employees and agents are
not members. The WhatsApp alert is not limited to that pool: it uses the
same recipient list as a specialist no-match, so tagged active admins are
included. Nobody is assigned individually.
"""

import datetime
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.db.models import User
from app.services.general_assignee import (
    GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS,
    general_pool_filters,
    is_general_pool_member,
    resolve_general_handover_assignees,
)
from app.services.handover_assignee import NO_POOL_MEMBER_NOTE, handover_without_specialist
from app.services.lead_handover import LeadHandoverService, clear_admin_alert_dedupe, forget_admin_alert


def _member(**overrides):
    base = dict(
        id="admin-1",
        is_active=True,
        is_approved=True,
        role="admin",
        receive_lead_handovers=True,
        assigned_locations=[],
        assigned_property_types=[],
        full_name="Pool Admin",
        email="pool@example.com",
        username="pool",
        created_at=datetime.datetime(2024, 1, 1),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


_QUIET_ENV = {
    "CHATWOOT_BOT_AGENT_ID": "",
    "CHATWOOT_BOT_AGENT_EMAIL": "",
    "APP_ENV": "",
    "ENVIRONMENT": "",
    "DB_HOST": "",
    "REDIS_HOST": "",
}


class GeneralPoolMembershipTests(unittest.TestCase):
    def test_untagged_admin_is_a_member_and_staff_roles_are_not(self):
        self.assertTrue(is_general_pool_member(_member(role="admin")))
        self.assertTrue(is_general_pool_member(_member(role="Admin")))
        self.assertFalse(is_general_pool_member(_member(role="employee")))
        self.assertFalse(is_general_pool_member(_member(role="agent", full_name="Agent Pool")))
        self.assertFalse(is_general_pool_member(_member(role="Employee")))
        self.assertFalse(is_general_pool_member(_member(role="viewer")))

    def test_inactive_and_unapproved_admins_are_excluded(self):
        self.assertFalse(is_general_pool_member(_member(is_active=False)))
        self.assertFalse(is_general_pool_member(_member(is_approved=False)))

    def test_receive_lead_handovers_is_not_required(self):
        """The flag defaults TRUE and the dashboard never edits it.

        Nick's rule is untagged admins. Requiring the flag would hide an
        admin whose column was cleared outside the UI.
        """
        self.assertFalse(GENERAL_POOL_REQUIRES_RECEIVE_LEAD_HANDOVERS)
        self.assertTrue(is_general_pool_member(_member(receive_lead_handovers=False)))
        self.assertTrue(is_general_pool_member(_member(receive_lead_handovers=None)))

    def test_tagged_admins_are_excluded(self):
        self.assertFalse(is_general_pool_member(_member(assigned_locations=["Bentong"])))
        self.assertFalse(is_general_pool_member(_member(assigned_property_types=["Rental"])))
        self.assertFalse(is_general_pool_member(_member(assigned_locations=["Bentong", ""])))

    def test_null_empty_and_blank_tags_are_untagged(self):
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=None,
            assigned_property_types=None,
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=[],
            assigned_property_types=[],
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations="",
            assigned_property_types="",
        )))
        self.assertTrue(is_general_pool_member(_member(
            assigned_locations=["", "  "],
            assigned_property_types=[None, ""],
        )))

    def test_ai_agent_account_is_excluded_by_name_or_email(self):
        self.assertFalse(is_general_pool_member(_member(full_name="AI Agent")))
        self.assertFalse(is_general_pool_member(_member(full_name="ai_agent", email="human@example.com")))
        self.assertFalse(is_general_pool_member(_member(
            full_name="Office Admin",
            username="ai-agent",
            email="human@example.com",
        )))
        self.assertFalse(is_general_pool_member(_member(
            full_name="Office Admin",
            email="ai-agent@inbox.example",
        )))
        self.assertTrue(is_general_pool_member(_member(
            full_name="Irene Admin",
            email="irene@example.com",
        )))

    def test_legacy_arrays_are_ignored_when_assigned_tags_are_empty(self):
        """Scorer fallback does not see a distinct legacy column on User."""
        user = _member(
            assigned_locations=[],
            assigned_property_types=None,
            specialization_locations=["Bentong"],
            specialization_property_types=["Rental"],
        )
        self.assertTrue(is_general_pool_member(user))

        orm = User(
            username="pool",
            email="pool-orm@example.com",
            hashed_password="x",
            role="admin",
            is_active=True,
            is_approved=True,
            receive_lead_handovers=False,
            assigned_locations=[],
            assigned_property_types=[],
        )
        self.assertEqual(list(orm.specialization_locations), [])
        self.assertTrue(is_general_pool_member(orm))
        orm.specialization_locations = ["Raub"]
        self.assertEqual(orm.assigned_locations, ["Raub"])
        self.assertFalse(is_general_pool_member(orm))

    def test_query_filters_admins_with_null_or_empty_assigned_arrays(self):
        statement = select(User).where(*general_pool_filters())
        sql = str(statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        ))
        self.assertIn("assigned_locations", sql)
        self.assertIn("assigned_property_types", sql)
        self.assertIn("cardinality", sql)
        self.assertIn("array_remove", sql)
        self.assertIn("is_active", sql)
        self.assertIn("is_approved", sql)
        self.assertIn("lower", sql)
        where = sql.split("WHERE", 1)[1]
        self.assertIn("admin", where)
        self.assertNotIn("employee", where)
        self.assertNotIn("receive_lead_handovers", where)
        self.assertNotIn("specialization_locations", sql)
        self.assertNotIn("specialization_property_types", sql)

    def test_resolver_returns_every_qualifying_admin(self):
        first = _member(id="user-first", full_name="First Admin", email="first@example.com")
        second = _member(id="user-second", full_name="Second Admin", email="second@example.com")
        employee = _member(id="user-employee", role="employee", full_name="Employee", email="employee@example.com")
        tagged = _member(
            id="user-tagged",
            full_name="Tagged Admin",
            email="tagged@example.com",
            assigned_locations=["KL"],
        )
        bot = _member(id="user-bot", full_name="AI Agent", email="ai-agent@example.com")
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [
            second, employee, tagged, bot, first,
        ]
        found = resolve_general_handover_assignees(db)
        self.assertEqual([row.full_name for row in found], ["Second Admin", "First Admin"])
        db.close.assert_not_called()

    def test_crm_bot_identity_is_excluded_without_a_chatwoot_lookup(self):
        """Notification uses the crm phone, so a missing Chatwoot agent id is not a skip.

        A row whose own name or stored agent id is the bot is still excluded.
        """
        human = _member(id="user-human", full_name="Human Admin", email="human@example.com")
        named_bot = _member(id="user-bot", full_name="AI Agent", email="bot@example.com")
        staged_bot = _member(
            id="user-staged",
            full_name="Human Admin",
            email="staged@example.com",
            chatwoot_agent_id=1,
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [human, named_bot, staged_bot]
        with patch.dict(os.environ, _QUIET_ENV, clear=False):
            kept = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in kept], ["human@example.com", "staged@example.com"])

        db.query.return_value.filter.return_value.all.return_value = [human, staged_bot]
        staging = dict(_QUIET_ENV)
        staging["APP_ENV"] = "staging"
        with patch.dict(os.environ, staging, clear=False):
            dropped = resolve_general_handover_assignees(db)
        self.assertEqual([row.email for row in dropped], ["human@example.com"])

    def test_empty_pool_posts_no_pool_member_and_keeps_the_admin_alert(self):
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs.get("template_name"))
            return {"messages": [{"id": "wamid.1"}]}

        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = []
        with patch("app.services.general_assignee.SessionLocal", return_value=db), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign, \
             patch("app.services.lead_handover.send_private_note", side_effect=_note), \
             patch("app.services.lead_handover.send_whatsapp_template", side_effect=_template), \
             patch("app.services.lead_handover.assign_agent") as assign, \
             patch("app.services.lead_handover.get_agent_id_by_email", return_value=9), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                inbox_id=4,
                photo_urls=["https://inbox.example/rails/active_storage/blobs/photo.jpg"],
            )
        self.assertFalse(result["assignment_verified"])
        self.assertTrue(result["admin_alert"])
        self.assertTrue(result["unassigned"])
        self.assertTrue(any("No general assignee was found" in note for note in notes))
        self.assertTrue(any("is unassigned" in note for note in notes))
        self.assertTrue(any("Photo: https://inbox.example/rails/active_storage/blobs/photo.jpg" in note for note in notes))
        self.assertIn(NO_POOL_MEMBER_NOTE, notes)
        self.assertTrue(any(note.strip() == "no pool member" for note in notes))
        self.assertFalse(any("no pool member" in note and "@" in note for note in notes))
        alert_notes = [note for note in notes if "Admin-only handover" in note]
        self.assertTrue(alert_notes)
        self.assertIn("Irene Leong", alert_notes[0])
        self.assertTrue(templates)
        assign.assert_not_called()
        unassign.assert_called_once_with(453)
        db.close.assert_called()

    def test_unassign_failure_does_not_claim_the_conversation_was_cleared(self):
        notes = []

        def _note(_cid, content):
            notes.append(content)

        with patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": None}), \
             patch("app.services.handover_assignee.unassign_agent", return_value=False), \
             patch("app.services.lead_handover.send_private_note", side_effect=_note), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                photo_urls=[],
            )
        self.assertFalse(result["unassigned"])
        self.assertTrue(any("Unassign failed" in note for note in notes))
        self.assertTrue(any("Photo: no attachment URL" in note for note in notes))
        self.assertFalse(any("is unassigned" in note for note in notes))
        self.assertIn("no pool member", notes)

    def _pool(self):
        return [
            _member(id="ada", full_name="Ada Admin", email="ada@example.com", phone_number="+60198887777"),
            _member(id="ben", full_name="Ben Admin", email="ben@example.com", phone_number="+60197776666"),
            _member(id="dup", full_name="Irene Duplicate", email="dup@example.com", phone_number="01165144931"),
            _member(id="user-nophone", full_name="No Phone", email="nophone@example.com", phone_number=""),
            _member(
                id="tagged",
                full_name="Tagged Admin",
                email="tagged@example.com",
                phone_number="+60191112222",
                assigned_locations=["KL"],
            ),
            _member(id="bot", full_name="AI Agent", email="ai-agent@example.com", phone_number="+60193334444"),
        ]

    def test_every_qualifying_admin_is_alerted_once_and_deduped(self):
        clear_admin_alert_dedupe()
        notes = []
        templates = []

        def _note(_cid, content):
            notes.append(content)

        def _template(**kwargs):
            templates.append(kwargs)
            return {"messages": [{"id": "wamid.1"}]}

        quiet = dict(_QUIET_ENV)
        quiet["CHATWOOT_ADMIN_TEAM_ID"] = ""
        roster = self._pool()
        db = _db(roster)
        service = LeadHandoverService(
            send_template_func=_template,
            send_private_note_func=_note,
            update_status_func=lambda *_args, **_kwargs: {"status": "open"},
            session_factory=lambda: (_ for _ in ()).throw(RuntimeError("live session is not used")),
        )
        expected = [item["phone"] for item in service.get_admin_recipients(db=db)]
        with patch.dict(os.environ, quiet, clear=False), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign, \
             patch("app.services.handover_assignee.assign_team") as assign_team, \
             patch("app.services.lead_handover.assign_agent") as assign_agent, \
             self.assertLogs("app.services.general_assignee", level="INFO") as logs:
            result = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=roster,
                db=db,
                service=service,
                photo_urls=["https://inbox.example/photo.jpg"],
            )
            phones = [item["to_phone"] for item in templates]
            self.assertEqual(phones, expected)
            self.assertEqual(phones[0], "+601165144931")
            self.assertIn("+14709202239", phones)
            self.assertIn("+60198887777", phones)
            self.assertIn("+60191112222", phones)
            self.assertEqual(len(phones), len(set(phones)))
            self.assertTrue(all(item["template_name"] == "new_lead_alert_utility" for item in templates))
            self.assertEqual(result["notified"], [item["name"] for item in service.get_admin_recipients(db=db)])
            self.assertFalse(result["assignment_verified"])
            self.assertTrue(result["unassigned"])
            self.assertFalse(result["team_assigned"])
            joined = "\n".join(notes)
            self.assertIn("Tagged Admin", joined)
            self.assertIn("Ada Admin", joined)
            self.assertEqual(sum("Notified:" in note for note in notes), 1)
            self.assertNotIn("Private alert for admins only", joined)
            self.assertIn("Irene Leong", joined)
            self.assertIn("+14709202239", joined)
            self.assertTrue(any("Photo: https://inbox.example/photo.jpg" in note for note in notes))
            self.assertNotIn("no pool member", notes)
            self.assertIn("General pool skip user=user-nophone reason=no_phone", "\n".join(logs.output))
            assign_agent.assert_not_called()
            assign_team.assert_not_called()
            unassign.assert_called_once_with(453)

            again = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Second photo while the handover is open.",
                assignees=roster,
                db=db,
                service=service,
                handover_active=True,
                alert_already_sent=True,
            )
            self.assertTrue(again["alert_skipped"])
            self.assertEqual(len(templates), len(phones))
            self.assertEqual(unassign.call_count, 1)

            forget_admin_alert(453)
            handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Fresh photo after resolve.",
                assignees=roster,
                db=db,
                service=service,
                handover_active=False,
                alert_already_sent=False,
            )
            self.assertEqual(len(templates), len(phones) * 2)
            self.assertEqual([item["to_phone"] for item in templates[len(phones):]], phones)

    def test_team_assign_when_configured_and_unassign_when_not(self):
        clear_admin_alert_dedupe()
        notes = []
        admin = _member(id="ada", full_name="Ada Admin", email="ada@example.com", phone_number="+60198887777")
        tagged = _member(
            id="tagged",
            full_name="Tagged Admin",
            email="tagged@example.com",
            phone_number="+60191112222",
            assigned_locations=["KL"],
        )
        db = _db([admin, tagged])
        with patch.dict(os.environ, {"CHATWOOT_ADMIN_TEAM_ID": "15"}, clear=False), \
             patch("app.services.handover_assignee.unassign_agent") as unassign, \
             patch("app.services.handover_assignee.assign_team", return_value=True) as assign_team, \
             patch("app.services.lead_handover.assign_agent") as assign_agent, \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            assigned = handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
                assignees=[admin],
                db=db,
            )
        self.assertTrue(assigned["team_assigned"])
        self.assertEqual(assigned["team_id"], 15)
        self.assertFalse(assigned["unassigned"])
        self.assertFalse(assigned["assignment_verified"])
        assign_team.assert_called_once_with(453, 15)
        unassign.assert_not_called()
        assign_agent.assert_not_called()
        self.assertTrue(any("Notified:" in note and "Ada Admin" in note for note in notes))
        self.assertNotIn("no pool member", notes)

        notes.clear()
        clear_admin_alert_dedupe()
        with patch.dict(os.environ, {"CHATWOOT_ADMIN_TEAM_ID": ""}, clear=False), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign_again, \
             patch("app.services.handover_assignee.assign_team") as assign_team_again, \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            cleared = handover_without_specialist(
                454,
                reason="undeliverable_131026",
                note="WhatsApp did not deliver.",
                assignees=[admin, tagged],
                db=db,
            )
        self.assertTrue(cleared["unassigned"])
        self.assertFalse(cleared["team_assigned"])
        unassign_again.assert_called_once_with(454)
        assign_team_again.assert_not_called()
        self.assertTrue(any("Notified:" in note and "Ada Admin" in note for note in notes))

    def test_lookup_error_does_not_claim_the_pool_was_empty(self):
        notes = []
        with patch("app.services.handover_assignee.resolve_general_pool", return_value={"users": [], "error": "db down"}), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True), \
             patch("app.services.lead_handover.send_private_note", side_effect=lambda _cid, content: notes.append(content)), \
             patch("app.services.lead_handover.send_whatsapp_template", return_value={"messages": [{"id": "1"}]}), \
             patch("app.services.lead_handover.update_conversation_status", return_value={"status": "open"}):
            handover_without_specialist(
                453,
                reason="photo_no_match",
                note="Caption-less sign photo needs an agent.",
            )
        self.assertTrue(any("lookup failed" in note for note in notes))
        self.assertNotIn("no pool member", notes)


def _db(rows):
    """User queries return ``rows``. Other models look empty, so dispatch does not invent a customer."""
    db = MagicMock()

    def query(model):
        result = MagicMock()
        if getattr(model, "__name__", "") == "User":
            result.filter.return_value.all.return_value = list(rows)
        else:
            result.filter.return_value.all.return_value = []
            result.filter.return_value.first.return_value = None
        return result

    db.query.side_effect = query
    return db


def _handover_roster():
    """Mixed crm rows. Only untagged approved active admins with a phone are the pool."""
    return [
        _member(
            id="loc",
            full_name="Location Tagged",
            email="loc@example.com",
            phone_number="+60191110001",
            assigned_locations=["Bentong"],
            assigned_property_types=[],
        ),
        _member(
            id="typ",
            full_name="Type Tagged",
            email="typ@example.com",
            phone_number="+60192220002",
            assigned_locations=[],
            assigned_property_types=["Rental"],
        ),
        _member(
            id="open",
            full_name="Open Admin",
            email="open@example.com",
            phone_number="+60193330003",
            receive_lead_handovers=False,
        ),
        _member(
            id="open-spaced",
            full_name="Open Admin Spaced",
            email="open-spaced@example.com",
            phone_number="+60 19-333 0003",
        ),
        _member(id="user-nophone", full_name="No Phone", email="nophone@example.com", phone_number=""),
        _member(
            id="inactive",
            full_name="Inactive Admin",
            email="inactive@example.com",
            phone_number="+60194440004",
            is_active=False,
        ),
        _member(
            id="unapproved",
            full_name="Unapproved Admin",
            email="unapproved@example.com",
            phone_number="+60195550005",
            is_approved=False,
        ),
        _member(
            id="employee",
            full_name="Employee Ada",
            email="employee@example.com",
            phone_number="+60196660006",
            role="employee",
        ),
        _member(
            id="agent",
            full_name="Agent Ada",
            email="agent@example.com",
            phone_number="+60196660016",
            role="agent",
        ),
        _member(
            id="bot",
            full_name="AI Agent",
            email="ai-agent@example.com",
            phone_number="+60197770007",
        ),
        _member(
            id="blank",
            full_name="Blank Tags",
            email="blank@example.com",
            phone_number="+60198880008",
            assigned_locations="",
            assigned_property_types=["", "  "],
        ),
        _member(
            id="nulls",
            full_name="Null Tags",
            email="nulls@example.com",
            phone_number="+60191000010",
            assigned_locations=None,
            assigned_property_types=None,
        ),
        _member(
            id="fallback-dup",
            full_name="Fallback Duplicate",
            email="fallback@example.com",
            phone_number="14709202239",
        ),
        _member(
            id="irene-local",
            full_name="Irene Local",
            email="irene-local@example.com",
            phone_number="01165144931",
        ),
    ]


_HANDOVER_PHONES = [
    "+601165144931",
    "+14709202239",
    "+60193330003",
    "+60198880008",
    "+60191000010",
]


def _alert_service(templates):
    return LeadHandoverService(
        get_active_agents_func=lambda: [],
        send_template_func=lambda **kwargs: templates.append(kwargs) or {"messages": [{"id": "wamid.1"}]},
        send_contact_func=MagicMock(),
        send_private_note_func=MagicMock(),
        apply_label_func=MagicMock(),
        set_priority_func=MagicMock(),
        update_status_func=MagicMock(),
        get_or_create_contact_func=MagicMock(return_value=1),
        create_conversation_func=MagicMock(return_value=2),
        get_agent_id_func=lambda email: 77,
        assign_agent_func=lambda conversation_id, agent_id: True,
        session_factory=lambda: (_ for _ in ()).throw(RuntimeError("live session is not used")),
    )


class HandoverAlertRecipientScopeTests(unittest.TestCase):
    def setUp(self):
        clear_admin_alert_dedupe()

    def test_photo_and_131026_alerts_use_the_no_match_admin_list(self):
        """Tagged active admins are texted. The untagged pool is no longer the alert list."""
        db = _db(_handover_roster())
        templates = []
        notes = []
        service = LeadHandoverService(
            send_template_func=lambda **kwargs: templates.append(kwargs) or {"messages": [{"id": "wamid.1"}]},
            send_private_note_func=lambda _cid, content: notes.append(content) or True,
            update_status_func=lambda *_args, **_kwargs: {"status": "open"},
            session_factory=lambda: (_ for _ in ()).throw(RuntimeError("live session is not used")),
        )
        pool_only = [item["phone"] for item in service.get_admin_recipients(db=db, untagged_only=True)]
        self.assertEqual(pool_only, _HANDOVER_PHONES)
        no_match = [item["phone"] for item in service.get_admin_recipients(db=db)]
        self.assertEqual(no_match[0], "+601165144931")
        self.assertIn("+60191110001", no_match)
        self.assertIn("+60192220002", no_match)
        self.assertTrue(any("14709202239" in phone for phone in no_match))

        quiet = dict(_QUIET_ENV)
        quiet["CHATWOOT_ADMIN_TEAM_ID"] = ""
        with patch.dict(os.environ, quiet, clear=False), \
             patch("app.services.handover_assignee.unassign_agent", return_value=True) as unassign, \
             patch("app.services.handover_assignee.assign_team") as assign_team, \
             self.assertLogs("app.services.general_assignee", level="INFO") as logs:
            for reason, conversation_id in (("photo_no_match", 8801), ("undeliverable_131026", 8802)):
                with self.subTest(reason=reason):
                    templates.clear()
                    notes.clear()
                    clear_admin_alert_dedupe()
                    result = handover_without_specialist(
                        conversation_id,
                        reason=reason,
                        note="Needs an admin.",
                        service=service,
                        db=db,
                    )
                    phones = [item["to_phone"] for item in templates]
                    self.assertEqual(phones, no_match)
                    self.assertNotEqual(phones, pool_only)
                    self.assertEqual(len(phones), len(set(phones)))
                    self.assertTrue(all(item["template_name"] == "new_lead_alert_utility" for item in templates))
                    self.assertEqual(
                        result["notified"],
                        [item["name"] for item in service.get_admin_recipients(db=db)],
                    )
                    self.assertTrue(result["admin_alert"])
                    self.assertFalse(result["assignment_verified"])
                    self.assertTrue(result["unassigned"])
                    self.assertFalse(result["team_assigned"])
                    joined = "\n".join(notes)
                    self.assertIn("Location Tagged", joined)
                    self.assertIn("Type Tagged", joined)
                    self.assertNotIn(NO_POOL_MEMBER_NOTE, notes)
        self.assertIn("General pool skip user=user-nophone reason=no_phone", "\n".join(logs.output))
        self.assertEqual(unassign.call_count, 2)
        assign_team.assert_not_called()
        db.close.assert_not_called()

    def test_non_handover_callers_still_include_tagged_admins(self):
        """below_threshold, intent_incompatible, out-of-scope, admin-only, and the winner copy stay on all active admins."""
        rows = [
            _member(
                id="loc",
                full_name="Location Tagged",
                email="loc@example.com",
                phone_number="+60191110001",
                assigned_locations=["Bentong"],
            ),
            _member(
                id="typ",
                full_name="Type Tagged",
                email="typ@example.com",
                phone_number="+60192220002",
                assigned_property_types=["Rental"],
            ),
            _member(id="open", full_name="Open Admin", email="open@example.com", phone_number="+60193330003"),
            _member(id="bot", full_name="AI Agent", email="ai-agent@example.com", phone_number="+60197770007"),
        ]
        db = _db(rows)
        templates = []
        service = _alert_service(templates)
        all_admins = [item["phone"] for item in service.get_admin_recipients(db=db)]
        self.assertEqual(all_admins, [
            "+601165144931",
            "+60191110001",
            "+60192220002",
            "+60193330003",
            "+60197770007",
            "+14709202239",
        ])

        def sent():
            phones = [item["to_phone"] for item in templates]
            templates.clear()
            return phones

        alert = service._alert_admins_no_specialist(
            conversation_id=9101,
            reason="below_threshold",
            score=0,
            db=db,
            customer_name="Nick",
            customer_phone="+601200000330",
            intent="BUYER",
            location="Unknown",
            property_type="Shop",
            budget="Not Specified",
            conversation_summary="No specialist",
            cw_link="",
            inbox_id=1,
            template_phone_number_id="",
        )
        self.assertEqual(alert["routed_to"], all_admins)
        self.assertEqual(sent(), all_admins)
        self.assertFalse(alert.get("alert_suppressed"))

        rental_only = {
            "name": "Rental Agent",
            "phone_number": "+60120000088",
            "email": "rent@example.com",
            "assigned_locations": ["Bentong"],
            "assigned_property_types": ["Rental"],
        }
        service.get_active_agents_func = lambda: [rental_only]
        incompatible = service.dispatch(
            conversation_id=9102,
            customer_name="Nick",
            customer_phone="+601200000330",
            intent="BUYER",
            location="Bentong",
            property_type="Residential",
            budget="RM 400,000",
            conversation_summary="Buyer, not a tenant.",
            db=db,
        )
        self.assertEqual(incompatible["status"], "intent_incompatible")
        self.assertEqual(incompatible["routed_to"], all_admins)
        self.assertNotIn("+60120000088", incompatible["routed_to"])
        self.assertEqual(sent(), all_admins)

        service.get_active_agents_func = lambda: []
        out_of_scope = service.dispatch(
            conversation_id=9103,
            customer_name="Job Seeker",
            customer_phone="+601200000330",
            intent="OUT_OF_SCOPE",
            location="N/A",
            property_type="N/A",
            budget="N/A",
            conversation_summary="Asked for a job.",
            db=db,
        )
        self.assertEqual(out_of_scope["routed_to"], all_admins)
        self.assertEqual(sent(), all_admins)

        admin_only = service.dispatch(
            conversation_id=9104,
            customer_name="Simulation",
            customer_phone="N/A (Admin Simulation)",
            intent="BUYER",
            location="Bentong",
            property_type="Land",
            budget="Not Specified",
            conversation_summary="Admin-only simulation.",
            admin_only=True,
            db=db,
        )
        self.assertEqual(admin_only["routed_to"], all_admins)
        self.assertEqual(sent(), all_admins)

        specialist = {
            "name": "Sale Agent",
            "phone_number": "+60120000077",
            "email": "sale.agent@example.com",
            "assigned_locations": ["Bentong"],
            "assigned_property_types": ["Land / Agriculture"],
        }
        service.get_active_agents_func = lambda: [specialist]
        winner = service.dispatch(
            conversation_id=9105,
            customer_name="Mr. Wong",
            customer_phone="+60179998888",
            intent="BUYER",
            location="Bentong",
            property_type="Land / Agriculture",
            budget="RM 800,000",
            conversation_summary="Agricultural land in Bentong.",
            db=db,
        )
        self.assertEqual(winner["status"], "success")
        self.assertEqual(winner["routed_to"], ["+60120000077"] + all_admins)
        self.assertEqual(sent(), ["+60120000077"] + all_admins)


if __name__ == "__main__":
    unittest.main()
