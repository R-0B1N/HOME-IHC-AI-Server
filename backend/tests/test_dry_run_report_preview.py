"""Dry-run weekly report preview: in-memory overlay, no database or send writes."""

import csv
import io
import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.recategorize import router as recategorize_router
from app.core.auth import require_admin
from app.services.classification_config import use_legacy_weekly_template, weekly_template_name
from app.services.recategorize_service import (
    CSV_COLUMNS,
    MemoryJobStore,
    build_dry_run_summary,
    execute_dry_run,
    load_summary_for_job,
    write_report_preview,
)
from app.services.reporting import (
    BuyerReportGenerator,
    ConsolidatedWeeklyReportGenerator,
)


def _customer(phone, name, conv_ids, metadata):
    return SimpleNamespace(
        id=phone,
        contact_name=name,
        email="",
        phone_number=phone,
        conversation_ids=list(conv_ids),
        metadata_json=dict(metadata),
        created_at=None,
        last_interaction=None,
        updated_at=None,
    )


class RecordingSession:
    """Stands in for a SQLAlchemy session and records every call."""

    def __init__(self, customers):
        self.customers = list(customers)
        self.calls = []

    def query(self, model):
        self.calls.append(("query", getattr(model, "__name__", str(model))))
        return self

    def all(self):
        self.calls.append(("all",))
        return list(self.customers)

    def commit(self):
        self.calls.append(("commit",))
        raise AssertionError("commit")

    def add(self, *_args, **_kwargs):
        self.calls.append(("add",))
        raise AssertionError("add")

    def delete(self, *_args, **_kwargs):
        self.calls.append(("delete",))
        raise AssertionError("delete")

    def flush(self, *_args, **_kwargs):
        self.calls.append(("flush",))
        raise AssertionError("flush")

    def execute(self, *_args, **_kwargs):
        self.calls.append(("execute",))
        raise AssertionError("execute")

    def rollback(self):
        self.calls.append(("rollback",))
        raise AssertionError("rollback")


def _sheet_names(path):
    xml = zipfile.ZipFile(path).read("xl/workbook.xml").decode("utf-8")
    return xml


class DryRunSummaryTests(unittest.TestCase):
    def test_summary_counts_samples_and_uncertain_reasons(self):
        rows = [
            {
                "conversation_id": "11",
                "contact": "Mei",
                "proposed_category": "seller",
                "proposed_temperature": "hot",
                "confidence": "high",
                "reason": "explicit_seller",
                "evidence_quote": "sell my land",
                "label_adds": "seller",
                "label_removes": "buyer",
            },
            {
                "conversation_id": "12",
                "contact": "Tan",
                "proposed_category": "buyer",
                "proposed_temperature": "warm",
                "confidence": "high",
                "reason": "explicit_buyer",
                "evidence_quote": "buy",
                "label_adds": "",
                "label_removes": "",
            },
            {
                "conversation_id": "13",
                "contact": "Unclear",
                "proposed_category": "uncertain",
                "proposed_temperature": "uncertain",
                "confidence": "low",
                "reason": "rule_llm_disagreement",
                "evidence_quote": "hello",
                "label_adds": "uncertain|needs-review",
                "label_removes": "buyer",
            },
        ]
        summary = build_dry_run_summary(rows)
        matrix = summary["by_category_temperature"]
        self.assertEqual(matrix["seller"]["hot"], 1)
        self.assertEqual(matrix["buyer"]["warm"], 1)
        self.assertEqual(matrix["uncertain"]["uncertain"], 1)
        self.assertEqual(matrix["agent"]["hot"], 0)
        self.assertEqual(matrix["tenant"]["cold"], 0)
        self.assertEqual(matrix["landlord"]["warm"], 0)
        self.assertEqual(summary["label_change_counts"]["adds"], 3)
        self.assertEqual(summary["label_change_counts"]["removes"], 2)
        self.assertEqual(summary["samples"]["seller"][0]["contact"], "Mei")
        self.assertEqual(summary["samples"]["seller"][0]["proposed_temperature"], "hot")
        self.assertEqual(len(summary["uncertain"]), 1)
        self.assertEqual(summary["uncertain"][0]["reason"], "rule_llm_disagreement")
        self.assertEqual(summary["uncertain"][0]["conversation_id"], "13")
        self.assertEqual(summary["row_count"], 3)

    def test_older_csv_without_label_columns_is_recomputed(self):
        summary = build_dry_run_summary([
            {
                "conversation_id": "9",
                "contact": "Old",
                "current_labels": "human-handover|buyer|hot",
                "proposed_category": "seller",
                "proposed_temperature": "hot",
                "confidence": "high",
                "reason": "explicit_seller",
            }
        ])
        self.assertEqual(summary["by_category_temperature"]["seller"]["hot"], 1)
        self.assertEqual(summary["label_change_counts"]["adds"], 1)
        self.assertEqual(summary["label_change_counts"]["removes"], 1)
        self.assertEqual(summary["samples"]["seller"][0]["label_adds"], "seller")
        self.assertEqual(summary["samples"]["seller"][0]["label_removes"], "buyer")

    def test_dry_run_csv_has_temperature_and_label_changes(self):
        def fetch_page(conversation_id, before):
            if before is None:
                return [{
                    "id": 80,
                    "message_type": 0,
                    "private": False,
                    "content": "I want to sell my land in Bentong, asking price is RM 500,000",
                }]
            return []

        customer = _customer(
            "+60111222333",
            "Mei",
            [9],
            {"intent_category": "buyer", "lead_temp": "hot", "classification_source": "manual"},
        )
        sends = [
            "app.services.chatwoot.apply_label",
            "app.services.chatwoot.send_message",
            "app.services.chatwoot.send_whatsapp_template",
            "app.services.chatwoot.send_message_with_attachment",
            "app.services.chatwoot.get_or_create_contact",
            "app.services.session_manager.SessionManager.reset_session",
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MemoryJobStore()
            job = store.create_job(
                output_csv=os.path.join(directory, "batch.csv"),
                output_xlsx=os.path.join(directory, "batch.xlsx"),
            )
            patches = [patch(target) for target in sends]
            mocks = [item.start() for item in patches]
            try:
                outcome = execute_dry_run(
                    customers=[customer],
                    fetch_page=fetch_page,
                    fetch_details=lambda conversation_id: {"labels": ["human-handover", "buyer", "hot"]},
                    store=store,
                    batch_id=job["batch_id"],
                    llm_classify=lambda texts: "tenant",
                )
            finally:
                for item in patches:
                    item.stop()
            for mock in mocks:
                mock.assert_not_called()
            with open(outcome["output_csv"], encoding="utf-8") as handle:
                header = next(csv.reader(handle))
            self.assertEqual(header, CSV_COLUMNS)
            self.assertIn("proposed_temperature", header)
            self.assertIn("label_adds", header)
            self.assertIn("label_removes", header)
            self.assertIn("confidence", header)
            self.assertIn("reason", header)
            saved = outcome["rows"][0]
            self.assertEqual(saved["proposed_category"], "seller")
            self.assertIn(saved["proposed_temperature"], {"hot", "warm", "cold"})
            self.assertIn("seller", saved["label_adds"].split("|"))
            self.assertIn("buyer", saved["label_removes"].split("|"))
            self.assertEqual(saved["confidence"], "high")
            self.assertTrue(saved["reason"])
            self.assertTrue(os.path.exists(outcome["summary_json"]))
            summary = outcome["summary"]
            self.assertEqual(summary["by_category_temperature"]["seller"][saved["proposed_temperature"]], 1)
            self.assertGreaterEqual(summary["label_change_counts"]["adds"], 1)
            self.assertEqual(customer.metadata_json["intent_category"], "buyer")
            stored = store.get_job(job["batch_id"])["summary_json"]
            self.assertEqual(stored["by_category_temperature"]["seller"][saved["proposed_temperature"]], 1)


class OverlayPreviewTests(unittest.TestCase):
    def _people(self):
        staying = _customer("60100000001", "Stays Buyer", [1], {"intent_category": "buyer", "lead_temp": "cold"})
        moving = _customer("60100000002", "Becomes Seller", [2], {"intent_category": "buyer", "lead_temp": "cold"})
        unsure = _customer("60100000003", "Needs Review", [3], {"intent_category": "seller", "lead_temp": "hot"})
        return staying, moving, unsure

    def _rows(self):
        return [
            {
                "conversation_id": "2",
                "contact": "Becomes Seller",
                "proposed_category": "seller",
                "proposed_temperature": "hot",
                "confidence": "high",
                "reason": "explicit_seller",
                "evidence_quote": "sell",
                "current_labels": "buyer|cold",
                "label_adds": "seller|hot",
                "label_removes": "buyer|cold",
            },
            {
                "conversation_id": "3",
                "contact": "Needs Review",
                "proposed_category": "uncertain",
                "proposed_temperature": "uncertain",
                "confidence": "low",
                "reason": "rule_llm_disagreement",
                "evidence_quote": "",
                "current_labels": "seller|hot",
                "label_adds": "uncertain|needs-review",
                "label_removes": "seller|hot",
            },
        ]

    def test_overlay_moves_tab_without_session_writes(self):
        staying, moving, unsure = self._people()
        original = dict(moving.metadata_json)
        session = RecordingSession([staying, moving, unsure])
        overlay = {"2": {"proposed_category": "seller", "proposed_temperature": "hot"}}
        grouped = BuyerReportGenerator.rows_by_category(session, overlay=overlay)
        self.assertEqual([row[1] for row in grouped["buyer"]], ["Stays Buyer"])
        self.assertEqual([row[1] for row in grouped["seller"]], ["Becomes Seller", "Needs Review"])
        self.assertEqual(grouped["seller"][0][4], "Seller")
        self.assertEqual(grouped["seller"][0][5], "Hot")
        self.assertEqual(grouped["agent"], [])
        self.assertEqual(moving.metadata_json, original)
        self.assertEqual(moving.metadata_json["intent_category"], "buyer")
        self.assertEqual(session.calls, [("query", "Customer"), ("all",)])
        for forbidden in ("commit", "add", "delete", "flush", "execute", "rollback"):
            self.assertNotIn(forbidden, [name for name, *_rest in session.calls])

    def test_preview_workbook_has_seller_tab_banner_and_never_sends(self):
        staying, moving, unsure = self._people()
        session = RecordingSession([staying, moving, unsure])
        rows = self._rows()
        summary = build_dry_run_summary(rows)
        sends = [
            "app.services.chatwoot.apply_label",
            "app.services.chatwoot.send_message",
            "app.services.chatwoot.send_whatsapp_template",
            "app.services.chatwoot.send_message_with_attachment",
            "app.services.chatwoot.get_or_create_contact",
            "app.services.chatwoot.get_or_create_conversation",
            "app.services.session_manager.SessionManager.reset_session",
            "app.services.reporting.AdminWhatsAppDispatcher.dispatch_consolidated_report",
            "app.services.reporting.WeeklyDatabaseReportManager.generate_and_dispatch",
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "DRY_RUN_batch-preview_weekly_report_20261202.xlsx")
            patches = [patch(target) for target in sends]
            mocks = [item.start() for item in patches]
            try:
                with patch.dict(os.environ, {"REPORT_USE_LEGACY_TEMPLATE": "1"}):
                    self.assertTrue(use_legacy_weekly_template())
                    self.assertEqual(weekly_template_name(), "weekly_business_report_digest")
                    result = ConsolidatedWeeklyReportGenerator(output_dir=directory).generate_dry_run_preview(
                        db_session=session,
                        overlay={"2": {"proposed_category": "seller", "proposed_temperature": "hot"},
                                 "3": {"proposed_category": "uncertain", "proposed_temperature": "uncertain"}},
                        output_path=path,
                        batch_id="batch-preview",
                        label_change_counts=summary["label_change_counts"],
                        uncertain_rows=summary["uncertain"],
                        samples=summary["samples"],
                    )
                    self.assertTrue(use_legacy_weekly_template())
                    self.assertEqual(weekly_template_name(), "weekly_business_report_digest")
            finally:
                for item in patches:
                    item.stop()
            for mock in mocks:
                mock.assert_not_called()
            self.assertTrue(result["dry_run"])
            self.assertTrue(os.path.basename(result["file_path"]).startswith("DRY_RUN_"))
            self.assertFalse(any(name.startswith("Home_IHC_Weekly_Business_Report") for name in os.listdir(directory)))
            self.assertEqual(session.calls, [("query", "Customer"), ("all",)])
            self.assertEqual(moving.metadata_json["intent_category"], "buyer")

            import openpyxl
            workbook = openpyxl.load_workbook(result["file_path"])
            self.assertEqual(
                workbook.sheetnames,
                ["Executive Summary", "Buyer", "Seller", "Agent", "Tenant", "Landlord", "Uncertain"],
            )
            self.assertNotIn("Owner", workbook.sheetnames)
            self.assertNotIn("Owner Database", workbook.sheetnames)
            names = _sheet_names(result["file_path"])
            self.assertNotIn("Owner Database", names)
            self.assertIn('name="Seller"', names)
            self.assertNotIn('name="Owner"', names)

            def contacts(title):
                return [row[1] for row in workbook[title].iter_rows(min_row=2, values_only=True)]

            self.assertEqual(contacts("Buyer"), ["Stays Buyer"])
            self.assertEqual(contacts("Seller"), ["Becomes Seller"])
            self.assertEqual(contacts("Uncertain"), ["Needs Review"])
            summary_cells = [
                cell
                for row in workbook["Executive Summary"].iter_rows(values_only=True)
                for cell in row
                if cell is not None
            ]
            self.assertIn("DRY RUN", summary_cells)
            self.assertTrue(any("DRY RUN batch batch-preview" in str(cell) for cell in summary_cells))
            self.assertIn("Uncertain reason", summary_cells)
            self.assertTrue(any("rule_llm_disagreement" in str(cell) for cell in summary_cells))
            self.assertIn("DRY RUN label adds", summary_cells)
            self.assertEqual(result["total_sellers"], 1)
            self.assertEqual(result["total_buyers"], 1)
            self.assertEqual(result["uncertain_count"], 1)
            self.assertNotIn("total_owners", result)

    def test_write_report_preview_does_not_open_a_db_session_or_send(self):
        staying, moving, unsure = self._people()
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "DRY_RUN_batch9_weekly_report.xlsx")
            with patch("app.db.models.SessionLocal", side_effect=AssertionError("db session")), \
                    patch("app.services.chatwoot.send_whatsapp_template") as template, \
                    patch("app.services.chatwoot.apply_label") as labels, \
                    patch("app.services.chatwoot.send_message") as send, \
                    patch("app.services.reporting.WeeklyDatabaseReportManager.generate_and_dispatch") as dispatch:
                outcome = write_report_preview("batch9", [staying, moving, unsure], self._rows(), path)
            template.assert_not_called()
            labels.assert_not_called()
            send.assert_not_called()
            dispatch.assert_not_called()
            self.assertTrue(os.path.exists(outcome["file_path"]))
            self.assertTrue(outcome["filename"].startswith("DRY_RUN_"))
            self.assertEqual(outcome["summary"]["by_category_temperature"]["seller"]["hot"], 1)
            self.assertEqual(outcome["summary"]["uncertain"][0]["reason"], "rule_llm_disagreement")
            self.assertEqual(moving.metadata_json["intent_category"], "buyer")
            self.assertEqual(unsure.metadata_json["intent_category"], "seller")


class ReportPreviewEndpointTests(unittest.TestCase):
    def test_preview_and_summary_are_admin_only_and_do_not_write_the_job(self):
        staying, moving, unsure = OverlayPreviewTests()._people()
        rows = OverlayPreviewTests()._rows()
        with tempfile.TemporaryDirectory() as directory:
            csv_path = os.path.join(directory, "batch-preview.csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
            preview_path = os.path.join(directory, "DRY_RUN_batch-preview_weekly_report.xlsx")
            job = {
                "batch_id": "batch-preview",
                "mode": "dry_run",
                "status": "completed",
                "output_csv": csv_path,
                "output_xlsx": os.path.join(directory, "batch-preview.xlsx"),
                "summary_json": {"seller|hot": 1},
            }
            app = FastAPI()
            app.include_router(recategorize_router, prefix="/api/v1/recategorize")
            client = TestClient(app)
            denied = client.get("/api/v1/recategorize/jobs/batch-preview/report-preview")
            self.assertEqual(denied.status_code, 401)
            denied_summary = client.get("/api/v1/recategorize/jobs/batch-preview/summary")
            self.assertEqual(denied_summary.status_code, 401)

            app.dependency_overrides[require_admin] = lambda: SimpleNamespace(role="admin")
            store = SimpleNamespace(
                get_job=lambda batch_id: job if batch_id == "batch-preview" else None,
                update_job=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("update_job")),
                create_job=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("create_job")),
            )
            with patch("app.api.recategorize._store", return_value=store), \
                    patch("app.api.recategorize.load_customers_read_only", return_value=[staying, moving, unsure]), \
                    patch("app.api.recategorize.preview_workbook_path", return_value=preview_path), \
                    patch("app.db.models.SessionLocal", side_effect=AssertionError("db session")), \
                    patch("app.services.chatwoot.send_whatsapp_template") as template, \
                    patch("app.services.chatwoot.apply_label") as labels, \
                    patch("app.services.chatwoot.send_message_with_attachment") as attachment, \
                    patch("app.services.reporting.WeeklyDatabaseReportManager.generate_and_dispatch") as dispatch:
                summary_response = client.get("/api/v1/recategorize/jobs/batch-preview/summary")
                preview_response = client.get("/api/v1/recategorize/jobs/batch-preview/report-preview")
            template.assert_not_called()
            labels.assert_not_called()
            attachment.assert_not_called()
            dispatch.assert_not_called()
            self.assertEqual(summary_response.status_code, 200)
            body = summary_response.json()
            self.assertEqual(body["by_category_temperature"]["seller"]["hot"], 1)
            self.assertEqual(body["uncertain"][0]["reason"], "rule_llm_disagreement")
            self.assertEqual(body["label_change_counts"]["adds"], 4)
            self.assertEqual(preview_response.status_code, 200)
            self.assertIn("DRY_RUN_", preview_response.headers.get("content-disposition", ""))
            payload = preview_response.content
            self.assertTrue(payload[:2] == b"PK")
            workbook_xml = zipfile.ZipFile(io.BytesIO(payload)).read("xl/workbook.xml").decode("utf-8")
            self.assertIn("Seller", workbook_xml)
            self.assertNotIn("Owner Database", workbook_xml)
            self.assertNotIn('name="Owner"', workbook_xml)
            self.assertEqual(moving.metadata_json["intent_category"], "buyer")
            rebuilt = load_summary_for_job(job)
            self.assertEqual(rebuilt["by_category_temperature"]["seller"]["hot"], 1)


if __name__ == "__main__":
    unittest.main()
