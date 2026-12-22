import hashlib
import importlib
import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from PIL import Image

from expense_categories import CATEGORY_MATERIALS, CATEGORY_SUBCONTRACTOR_WORK
from customer_billing import expense_member, shift_member
from customer_report import prepare_customer_costs
from object_package_report import (
    _billing_breakdown, _customer_summary, _expense_description, _object_total_summary,
    _recover_report_share_tax, collect_object_expenses,
    expense_totals_by_currency, write_object_report_package,
)


def _document(identifier, *, status="confirmed", currency="SEK", date="2026-11-02",
              allocations=None, net="10.00", vat="2.00", gross="12.00"):
    return {
        "id": identifier,
        "client_id": f"client-{identifier}",
        "supplier_name": f"Supplier {identifier}",
        "invoice_number": f"INV-{identifier}",
        "document_date": date,
        "document_type": "invoice",
        "currency_code": currency,
        "net_amount": net,
        "vat_amount": vat,
        "gross_amount": gross,
        "verification_status": status,
        "has_original": bool(allocations),
        "attachments": [],
        "allocations": allocations or [],
    }


class ObjectPackageReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        windows_fonts = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
        regular = windows_fonts / "arial.ttf"
        bold = windows_fonts / "arialbd.ttf"
        if regular.is_file() and bold.is_file():
            pdfmetrics.registerFont(TTFont("ObjectPackageTestArial", str(regular)))
            pdfmetrics.registerFont(TTFont("ObjectPackageTestArialBold", str(bold)))
            cls.font, cls.bold_font = "ObjectPackageTestArial", "ObjectPackageTestArialBold"
        else:
            cls.font, cls.bold_font = "Helvetica", "Helvetica-Bold"

    def test_cover_shows_saved_split_for_work_trips_and_individual_material_shares(self):
        def allocation(value):
            return dict(object_id=42, destination="object", net_amount=str(value), gross_amount=str(value),
                        vat_amount="0", expense_category=CATEGORY_MATERIALS, expense_category_source="user")

        def work(identifier, hours, trips, billed):
            day = f"2026-11-0{identifier}"
            return dict(
                id=identifier, date=day, hours=hours, transport=trips, invoiced=billed,
                entry_type="work", sync_id=f"shift-{identifier}", company="Privat", object_name="Test project", employee="Tester",
                version=1, customer_pricing=json.dumps(dict(
                    version=1, base=500, travel=100, ob={}, company="Privat", object_name="Test project",
                    date_from=day, date_to=day, source="Test historical quote",
                )),
            )

        shifts = [work(1, 8, 1, True), work(2, 6, 0, False)]
        material = _document(11, allocations=[allocation(100), allocation(50)], net="150", vat="0", gross="150")
        foreign = _document(12, currency="EUR", allocations=[allocation(900)], net="900", vat="0", gross="900")
        changed = _document(13, allocations=[allocation(20)], net="20", vat="0", gross="20")
        material["sync_version"] = changed["sync_version"] = 1
        saved = [shift_member(shifts[0]), expense_member(material, 0), expense_member(changed, 0)]
        changed["allocations"][0] = allocation(30)
        report = prepare_customer_costs(dict(journal_rows=shifts, journal_segments={}, totals={"without_ob_hours": 14}))
        expenses, _ = collect_object_expenses([material, foreign, changed], 42)
        data = dict(object=dict(name="Test project", markning="P9999"), customer_report=report, language="sv",
                    expenses=expenses, include_customer_cost=True, expense_snapshot_available=True,
                    generated_at="2026-11-24 15:00", period_label="2026-11-01 — 2026-11-30",
                    billing_members={member["key"]: member for member in saved})
        figures = _customer_summary(report)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "billing-cover.pdf"
            write_object_report_package(target, data, font=self.font, bold_font=self.bold_font)
            pdf = PdfReader(target)
            cover = " ".join(pdf.pages[0].extract_text().split())
            full_text = " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)

        self.assertIn("Summa per status 4 200,00 SEK 3 050,00 SEK 30,00 SEK", cover)
        self.assertIn("Resor 100,00 SEK 0,00 SEK 0,00 SEK", cover)
        self.assertIn("Material och inköp 100,00 SEK 50,00 SEK 30,00 SEK", cover)
        self.assertIn("Andra valutor visas i kostnadsregistret", cover)
        self.assertIn("100,00 SEK · Fakturerat", full_text)
        self.assertIn("50,00 SEK · Kvar att fakturera", full_text)
        self.assertIn("30,00 SEK · Att kontrollera", full_text)

        del data["billing_members"][saved[1]["key"]]
        replacement = expense_member(material, 1)
        data["billing_members"][replacement["key"]] = replacement
        values, statuses, _ = _billing_breakdown(data, figures, shifts)
        self.assertEqual((statuses[11, 0], statuses[11, 1]), ("pending", "billed"))
        self.assertEqual(values["materials", "billed"], [Decimal(50)])
        self.assertEqual(values["materials", "pending"], [Decimal(100)])
        _, unavailable, _ = _billing_breakdown(dict(data, billing_members=None), figures, shifts)
        self.assertEqual(set(unavailable.values()), {"review"})

    def test_expense_projection_uses_only_confirmed_object_shares_once(self):
        source = _document(1, allocations=[
            {"object_id": 42, "destination": "object", "net_amount": "10.00",
             "vat_amount": "2.00", "gross_amount": "12.00", "rounding_amount": "0.00"},
            {"object_id": 42, "destination": "object", "net_amount": "5.00",
             "vat_amount": "1.00", "gross_amount": "6.00", "rounding_amount": "0.00"},
            {"object_id": 84, "destination": "object", "net_amount": "20.00",
             "vat_amount": "4.00", "gross_amount": "24.00", "rounding_amount": "0.00"},
        ])
        no_tax = _document(
            2, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": None,
                 "vat_amount": None, "gross_amount": "8.00", "rounding_amount": None},
                {"object_id": 42, "destination": "object", "net_amount": None,
                 "vat_amount": None, "gross_amount": None, "rounding_amount": None},
            ], net=None, vat=None, gross="8.00",
        )
        no_tax["document_type"] = "manual"
        unconfirmed = _document(
            3, status="requires_review", allocations=[{
                "object_id": 42, "destination": "object", "net_amount": "4.00",
                "vat_amount": "1.00", "gross_amount": "5.00",
            }], net="4.00", vat="1.00", gross="5.00",
        )
        company_share = _document(4, allocations=[{
            "object_id": 42, "destination": "company", "company_expense": True,
            "net_amount": "7.00", "vat_amount": "1.00", "gross_amount": "8.00",
        }])

        included, excluded = collect_object_expenses(
            [source, no_tax, unconfirmed, company_share], 42,
        )
        self.assertEqual(len(included), 2)
        self.assertEqual(included[0]["share"]["net_amount"], Decimal("15.00"))
        self.assertEqual(included[0]["share"]["vat_amount"], Decimal("3.00"))
        self.assertEqual(included[0]["share"]["gross_amount"], Decimal("18.00"))
        self.assertEqual(included[0]["share"]["rounding_amount"], Decimal("0.00"))
        self.assertIsNone(included[1]["share"]["net_amount"])
        self.assertIsNone(included[1]["share"]["vat_amount"])
        self.assertIsNone(included[1]["share"]["gross_amount"])
        self.assertEqual(
            included[1]["share"]["known_amounts"]["gross_amount"], Decimal("8.00"),
        )
        self.assertEqual(len(excluded), 1)
        self.assertIn("не подтверждён", excluded[0]["excluded_reason"])

        totals = expense_totals_by_currency(included)
        self.assertIsNone(totals["SEK"]["gross_amount"])
        self.assertEqual(totals["SEK"]["known_amounts"]["gross_amount"], Decimal("26.00"))
        self.assertEqual(totals["SEK"]["known_amounts"]["net_amount"], Decimal("15.00"))
        self.assertIsNone(totals["SEK"]["net_amount"])
        self.assertEqual(set(totals), {"SEK"})

    def test_object_net_total_uses_only_selected_share_and_keeps_currencies_separate(self):
        shared = _document(70, net="150.00", vat="30.00", gross="180.00", allocations=[
            {"object_id": 42, "destination": "object", "net_amount": "50.00",
             "vat_amount": "10.00", "gross_amount": "60.00", "rounding_amount": "0.00"},
            {"object_id": 84, "destination": "object", "net_amount": "100.00",
             "vat_amount": "20.00", "gross_amount": "120.00", "rounding_amount": "0.00"},
        ])
        expenses, excluded = collect_object_expenses([shared], 42)
        report = {
            "journal_rows": [{
                "entry_type": "work", "hours": 2, "transport": 1,
            }],
            "cost_lines": [
                {"label": "Arbete", "amount": "100.00", "quantity": 2},
                {"label": "Resa", "amount": "25.00", "quantity": 1, "rate": 25},
            ],
            "totals": {
                "work_amount": "100.00", "ob_amount": "0.00",
                "transport_amount": "25.00",
            },
        }
        data = {
            "customer_report": report, "expenses": expenses,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
        }
        summary = _object_total_summary(data, _customer_summary(report))

        self.assertEqual(expenses[0]["share"]["net_amount"], Decimal("50.00"))
        self.assertEqual(summary["known_sek_expense"], Decimal("50.00"))
        self.assertEqual(summary["known_total"], Decimal("175.00"))
        self.assertTrue(summary["complete"])

    def test_categorizing_parts_does_not_change_one_invoice_net_total(self):
        allocations = [
            {"object_id": 42, "destination": "object", "net_amount": "20.00",
             "vat_amount": "5.00", "gross_amount": "25.00", "rounding_amount": "0.00"},
            {"object_id": 42, "destination": "object", "net_amount": "10.00",
             "vat_amount": "2.50", "gross_amount": "12.50", "rounding_amount": "0.00"},
        ]
        document = _document(74, net="30.00", vat="7.50", gross="37.50",
                             allocations=allocations)
        report = {"journal_rows": [], "cost_lines": [],
                  "totals": {"work_amount": "0.00", "transport_amount": "0.00"}}
        unclassified, excluded = collect_object_expenses([document], 42)
        before = _object_total_summary({
            "customer_report": report, "expenses": unclassified,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
        }, _customer_summary(report))

        allocations[0].update(
            expense_category=CATEGORY_SUBCONTRACTOR_WORK,
            expense_category_source="user",
            expense_category_evidence="Invoice line 1",
        )
        allocations[1].update(
            expense_category=CATEGORY_MATERIALS,
            expense_category_source="user",
            expense_category_evidence="Invoice line 2",
        )
        categorized, excluded = collect_object_expenses([document], 42)
        after = _object_total_summary({
            "customer_report": report, "expenses": categorized,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
        }, _customer_summary(report))

        self.assertEqual(len(categorized), 1)
        self.assertEqual(before["known_sek_expense"], Decimal("30.00"))
        self.assertEqual(after["known_sek_expense"], Decimal("30.00"))
        self.assertEqual(before["known_total"], after["known_total"])
        self.assertEqual(before["supplier_net"], after["supplier_net"])
        self.assertEqual(after["supplier_net"][0]["document_count"], 1)
        categories = after["category_net_by_currency"]["SEK"]
        self.assertEqual(categories[CATEGORY_SUBCONTRACTOR_WORK]["known"], Decimal("20.00"))
        self.assertEqual(categories[CATEGORY_MATERIALS]["known"], Decimal("10.00"))

    def test_supplier_summary_keeps_partial_amounts_and_currencies_separate(self):
        def document(identifier, net, currency="SEK", supplier="Trade & Co", **kwargs):
            item = _document(identifier, currency=currency, net=net, allocations=[{
                "object_id": 42, "destination": "object", "net_amount": net,
            }], **kwargs)
            item["supplier_name"] = supplier
            return item

        expenses, excluded = collect_object_expenses([
            document(1, "12.50"),
            document(2, None, supplier="trade  & co"),
            document(3, "-2.50"),
            document(4, "30.00", currency="EUR"),
            document(5, "123.00", currency="USD", status="requires_review"),
            document(6, None, supplier=""),
            document(7, "44.00", currency="UNKNOWN"),
        ], 42)
        report = {"journal_rows": [], "cost_lines": [], "totals": {}}
        data = {
            "object": {"id": 42, "name": "Object"},
            "generated_at": "2026-11-03 12:00", "period_label": "2026-11-02",
            "customer_report": report, "language": "sv", "include_copies": False,
            "expenses": expenses, "excluded_expenses": excluded, "expense_snapshot_available": True,
        }
        summary = _object_total_summary(data, _customer_summary(report))
        self.assertEqual([
            (row["supplier"], row["currency"], row["known"], row["unknown_count"], row["document_count"])
            for row in summary["supplier_net"]
        ], [
            ("Trade & Co", "SEK", Decimal("10.00"), 1, 3),
            ("", "SEK", None, 1, 1),
            ("Trade & Co", "EUR", Decimal("30.00"), 0, 1),
            ("Trade & Co", "UNKNOWN", None, 0, 1),
        ])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "supplier-report.pdf"
            write_object_report_package(target, data, font=self.font, bold_font=self.bold_font)
            cover = " ".join(PdfReader(str(target)).pages[0].extract_text().split())

        self.assertIn("Trade & Co 3 10,00 SEK · delbelopp, total ofullständig", cover)
        self.assertIn("Okänd leverantör 1 Okänt · SEK", cover)
        self.assertIn("Trade & Co 1 30,00 EUR", cover)
        self.assertIn("Trade & Co 1 Valuta saknas", cover)

    def test_pdf_cover_shows_net_components_and_not_gross_expense(self):
        shared = _document(75, net="150.00", vat="30.00", gross="180.00", allocations=[
            {"object_id": 42, "destination": "object", "net_amount": "50.00",
             "vat_amount": "10.00", "gross_amount": "60.00", "rounding_amount": "0.00"},
            {"object_id": 84, "destination": "object", "net_amount": "100.00",
             "vat_amount": "20.00", "gross_amount": "120.00", "rounding_amount": "0.00"},
        ])
        expenses, excluded = collect_object_expenses([shared], 42)
        report = {
            "journal_rows": [{
                "date": "2026-11-02", "employee": "Worker", "comment": "Repair",
                "hours": 2, "transport": 1, "entry_type": "work", "sync_id": "work-1",
                "hours_confirmed": 1, "invoiced": 0,
            }],
            "journal_segments": {}, "prepared_rows": [],
            "cost_lines": [
                {"label": "Arbete", "quantity": 2, "unit": "h",
                 "rate": 50, "amount": "100.00"},
                {"label": "Resa", "quantity": 1, "unit": "st",
                 "rate": 25, "amount": "25.00"},
            ],
            "totals": {
                "work_amount": "100.00", "ob_amount": "0.00",
                "transport_amount": "25.00", "invoice_total": "125.00",
            },
            "warnings": [],
        }
        data = {
            "object": {"id": 42, "name": "Object", "markning": "p1041",
                       "company": "Customer", "is_active": 1},
            "period_label": "2026-11-02", "generated_at": "2026-11-03 12:00",
            "customer_report": report, "include_customer_cost": True,
            "include_copies": False, "expenses": expenses,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
            "incomplete_reasons": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "cover-report.pdf"
            write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
            )
            cover_text = PdfReader(str(target)).pages[0].extract_text()

        normalized_cover = " ".join(cover_text.split())
        self.assertIn("Работа · без НДС", normalized_cover)
        self.assertIn("Поездки · без НДС", normalized_cover)
        self.assertIn("Расходы без разбивки / Ej kategoriserade kostnader", normalized_cover)
        self.assertNotIn("Материалы и закупки · без НДС", normalized_cover)
        self.assertNotIn("Работы подрядчиков · без НДС", normalized_cover)
        self.assertIn("1 документ", normalized_cover)
        self.assertIn("50,00 SEK", cover_text)
        self.assertIn("Итого по объекту без НДС", cover_text)
        self.assertIn("175,00 SEK", cover_text)
        self.assertNotIn("60,00 SEK", cover_text)

    def test_pdf_cover_keeps_zero_total_refund_category_visible(self):
        refund = _document(76, net="0.00", vat="0.00", gross="0.00", allocations=[{
            "object_id": 42, "destination": "object", "net_amount": "0.00",
            "vat_amount": "0.00", "gross_amount": "0.00", "rounding_amount": "0.00",
            "expense_category": CATEGORY_MATERIALS,
            "expense_category_source": "user",
            "expense_category_evidence": "Проверено пользователем",
        }])
        expenses, excluded = collect_object_expenses([refund], 42)
        report = {
            "journal_rows": [], "journal_segments": {}, "prepared_rows": [],
            "cost_lines": [],
            "totals": {
                "work_amount": "0.00", "ob_amount": "0.00",
                "transport_amount": "0.00", "invoice_total": "0.00",
            },
            "warnings": [],
        }
        data = {
            "object": {"id": 42, "name": "Object", "markning": "p1041",
                       "company": "Customer", "is_active": 1},
            "period_label": "2026-11-02", "generated_at": "2026-11-03 12:00",
            "customer_report": report, "include_customer_cost": True,
            "include_copies": False, "expenses": expenses,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
            "incomplete_reasons": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "zero-refund-cover.pdf"
            write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
            )
            cover_text = " ".join(PdfReader(str(target)).pages[0].extract_text().split())

        self.assertIn("Материалы и закупки · без НДС", cover_text)
        self.assertIn("0,00 SEK", cover_text)
        self.assertNotIn("Работы подрядчиков · без НДС", cover_text)
        self.assertNotIn("Прочие расходы · без НДС", cover_text)

    def test_partial_net_and_unknown_work_or_travel_do_not_become_zero(self):
        missing_net = _document(71, net=None, vat=None, gross="20.00", allocations=[{
            "object_id": 42, "destination": "object", "net_amount": None,
            "vat_amount": None, "gross_amount": "20.00",
        }])
        foreign = _document(72, currency="EUR", allocations=[{
            "object_id": 42, "destination": "object", "net_amount": "10.00",
            "vat_amount": "2.00", "gross_amount": "12.00",
        }])
        expenses, excluded = collect_object_expenses([missing_net, foreign], 42)
        report = {
            "journal_rows": [{"entry_type": "work", "hours": 1, "transport": 1}],
            "cost_lines": [{"label": "Arbete", "amount": "100.00"}],
            "totals": {},
        }
        summary = _object_total_summary({
            "customer_report": report, "expenses": expenses,
            "excluded_expenses": excluded, "expense_snapshot_available": True,
        }, _customer_summary(report))

        self.assertEqual(summary["known_total"], Decimal("100.00"))
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["unknown_net_share_count"], 1)
        self.assertEqual(summary["foreign_share_count"], 1)
        self.assertIsNone(_customer_summary(report)["travel_amount"])
        self.assertIn("долей: 1", " ".join(summary["reasons"]))
        self.assertIn("не конвертированы", " ".join(summary["reasons"]))

    def test_work_total_sums_fast_price_and_addons_once_from_detail_lines(self):
        figures = _customer_summary({
            "journal_rows": [],
            "cost_lines": [
                {"label": "Fast pris 2026-01-01 – 2026-01-31", "amount": "1000.00"},
                {"label": "Arbete – extra utöver fast pris", "amount": "200.00"},
                {"label": "Kundtillägg – OB", "amount": "50.00"},
            ],
            "totals": {
                "work_amount": "1200.00", "ob_amount": "50.00",
                "invoice_total": "1250.00",
            },
        })

        self.assertEqual(figures["work_amount"], Decimal("1250.00"))
        self.assertTrue(figures["work_complete"])

    def test_report_only_net_recovery_requires_unique_object_and_gross_match(self):
        saved = _document(73, net=None, vat=None, gross="12.00", allocations=[
            {"object_id": 42, "destination": "object", "net_amount": None,
             "vat_amount": None, "gross_amount": "12.00"},
            {"object_id": 84, "destination": "object", "net_amount": None,
             "vat_amount": None, "gross_amount": "24.00"},
        ])
        expenses, _ = collect_object_expenses([saved], 42)
        data = {
            "object": {"id": 42, "markning": "p1041"},
            "expenses": expenses,
        }
        parts = [
            {"object_options": [{"id": 42}], "gross_amount": "12.00",
             "net_amount": "10.00", "vat_amount": "2.00", "rounding": "0.00"},
            {"object_options": [{"id": 84}], "gross_amount": "24.00",
             "net_amount": "20.00", "vat_amount": "4.00", "rounding": "0.00"},
        ]
        with patch(
            "object_package_report.extract_local_document",
            return_value=SimpleNamespace(pages=("original",), page_elements=((),), text="original"),
        ), patch(
            "object_package_report.verified_original_order_allocation_proposal",
            return_value=parts,
        ):
            _recover_report_share_tax(data, {"client-73": ["original.pdf"]}, {})

        self.assertEqual(expenses[0]["share"]["net_amount"], Decimal("10.00"))
        self.assertEqual(expenses[0]["share"]["vat_amount"], Decimal("2.00"))
        self.assertTrue(expenses[0]["share"]["net_recovered_from_original"])
        self.assertIsNone(saved["allocations"][0]["net_amount"])

    def test_whole_reverse_charge_invoice_in_report_and_pending_billing(self):
        original = dict(supplier_name="Electric AB", invoice_number="258", document_date="2026-11-25",
                        currency_code="SEK", document_type="invoice", reverse_charge=True,
                        net_amount="25000.00", vat_amount=None, gross_amount="25000.00", amount_due="25000.00",
                        field_sources={key: [{"kind": "invoice_total"}]
                                       for key in ("net_amount", "gross_amount", "amount_due")})
        share = dict(object_id=42, destination="object", gross_amount="25000.00",
                     expense_category=CATEGORY_SUBCONTRACTOR_WORK, expense_category_source="user")
        invoice = {**original, "id": 258, "verification_status": "confirmed", "allocations": [share]}
        data = dict(object={"id": 7, "server_id": 42, "name": "Bathroom"}, expense_snapshot_available=True,
                    period_label="2026-11-25", generated_at="2026-11-26", language="sv",
                    include_customer_cost=False, billing_members={})
        page = SimpleNamespace(pages=("original",), page_elements=((),), text="original")
        with tempfile.TemporaryDirectory() as folder, patch(
            "object_package_report.extract_local_document", return_value=page,
        ), patch("object_package_report.parse_invoice_pages", return_value=original), patch(
            "object_package_report.verified_original_order_allocation_proposal", return_value=[],
        ):
            for label, changes, can_recover in (
                ("entire", {}, True),
                ("split", {"allocations": [share, dict(destination="company", gross_amount="10")]}, False),
                ("partial", {"allocations": [dict(share, gross_amount="5000")]}, False),
                ("different invoice", {"invoice_number": "259"}, False),
                ("different currency", {"currency_code": "EUR"}, False),
                ("conflicting tax", {"allocations": [dict(share, vat_amount="5000")]}, False),
                ("conflicting net", {"net_amount": "20000"}, False),
            ):
                with self.subTest(label=label):
                    data["expenses"], _ = collect_object_expenses([{**invoice, **changes}], 42)
                    _recover_report_share_tax(data, {"258": ["invoice.pdf"]}, {})
                    self.assertEqual(data["expenses"][0]["share"]["net_amount"],
                                     Decimal("25000") if can_recover else None)
                    if label in {"entire", "partial"}:
                        pdf = Path(folder) / (label + ".pdf")
                        write_object_report_package(pdf, data, font=self.font, bold_font=self.bold_font)
                        cover = " ".join(PdfReader(str(pdf)).pages[0].extract_text().split())
                        value = "25 000,00 SEK" if can_recover else "Okänt"
                        self.assertIn("Underentreprenörers arbete 0,00 SEK " + value, cover)
                        self.assertIn("Underentreprenörers arbete · exkl. moms " + value, cover)
        self.assertNotIn("net_amount", share)

    def test_explicit_net_survives_transfer_without_inventing_vat(self):
        part = dict(destination="object", object_id=42, gross_amount="72074.00",
                    expense_category=CATEGORY_SUBCONTRACTOR_WORK, expense_category_source="user")
        original = _document(801, allocations=[part], net="72074.00", vat=None, gross="72074.00")
        fields = dict(original, amount_due="72074.00", reverse_charge=False,
                      field_sources={k: [{"kind": "invoice_total"}]
                                     for k in ("net_amount", "gross_amount", "amount_due")})
        self.assertEqual(collect_object_expenses([original], 43), ([], []))
        data = dict(object={"id": 7, "server_id": 42, "name": "Bathroom"}, expense_snapshot_available=True,
                    period_label="2026-11-02", generated_at="2026-11-03", language="sv",
                    include_customer_cost=False, billing_members={})
        snapshot = json.dumps(original)
        page = SimpleNamespace(pages=("page",), page_elements=((),), text="page")
        with patch("object_package_report.extract_local_document", return_value=page), patch(
            "object_package_report.parse_invoice_pages", return_value=fields,
        ), patch("object_package_report.verified_original_order_allocation_proposal", return_value=[]):
            data["expenses"], _ = collect_object_expenses([original, original], 42)
            for _ in range(2):
                _recover_report_share_tax(data, {"client-801": ["invoice.pdf"]}, {})
            expense, = data["expenses"]
            self.assertEqual(expense["share"]["net_amount"], Decimal("72074"))
            self.assertIsNone(expense["share"]["vat_amount"])
            with tempfile.TemporaryDirectory() as folder:
                pdf = Path(folder) / "confirmed.pdf"
                write_object_report_package(pdf, data, font=self.font, bold_font=self.bold_font)
                text = " ".join(" ".join(p.extract_text() for p in PdfReader(str(pdf)).pages).split())
                self.assertIn("Underentreprenörers arbete 0,00 SEK 72 074,00 SEK", text)
                self.assertIn("Moms ej angiven", text)
                self.assertNotIn("inte en fullständig nettosumma", text)
            for change in ({"net_amount": None}, {"net_amount": "70000"}, {"vat_amount": "10"},
                           {"supplier_name": "Other"}, {"document_date": "2026-10-03"},
                           {"allocations": [dict(part, gross_amount="100")]},
                           {"allocations": [dict(part, vat_amount="10")]}):
                data["expenses"], _ = collect_object_expenses([{**original, **change}], 42)
                _recover_report_share_tax(data, {"client-801": ["invoice.pdf"]}, {})
                self.assertIsNone(data["expenses"][0]["share"]["net_amount"], change)
            fields["field_sources"]["net_amount"] = [{"kind": "derived_from_stated_totals"}]
            data["expenses"], _ = collect_object_expenses([original], 42)
            _recover_report_share_tax(data, {"client-801": ["invoice.pdf"]}, {})
            self.assertIsNone(data["expenses"][0]["share"]["net_amount"])
        self.assertEqual(json.dumps(original), snapshot)

    def test_verified_single_rate_reconciles_every_share_before_project_filter(self):
        rows = [dict(destination="object", object_id=i, gross_amount=amount)
                for i, amount in enumerate(("8116.00", "5614.00", "5614.00"), 1)]
        saved = dict(_document(802, allocations=rows, net="15475.00", vat="3868.75", gross="19344.00"),
                     rounding_amount="0.25")
        fields = dict(saved, amount_due="19344.00", gross_amount="19343.75",
                      field_sources={k: [{"kind": "invoice_total"}] for k in (
                          "net_amount", "gross_amount", "amount_due", "vat_amount", "rounding_amount")})
        text = "Moms 25% 3 868,75 (15 475,00)"
        page = SimpleNamespace(pages=(text,), page_elements=((),), text=text)
        def recover(doc, target, paths=("invoice.pdf",)):
            expenses, _ = collect_object_expenses([doc], target)
            _recover_report_share_tax({"object": {"id": target}, "expenses": expenses},
                                      {"client-802": paths}, {})
            return expenses[0]["share"]
        with patch("object_package_report.extract_local_document", return_value=page), patch(
            "object_package_report.parse_invoice_pages", return_value=fields,
        ), patch("object_package_report.verified_original_order_allocation_proposal", return_value=[]):
            shares = [recover(saved, i) for i in (1, 2, 3)]
            for key, amounts in (("net_amount", ("6492.72", "4491.14", "4491.14")),
                                 ("vat_amount", ("1623.17", "1122.79", "1122.79")),
                                 ("rounding_amount", ("0.11", "0.07", "0.07"))):
                self.assertEqual([s[key] for s in shares], list(map(Decimal, amounts)))
                self.assertEqual(sum(s[key] for s in shares), Decimal(saved[key]))
            self.assertTrue(all(s["net_proportional"] for s in shares))
            for s in shares:
                self.assertEqual(s["net_amount"] + s["vat_amount"] + s["rounding_amount"], s["gross_amount"])
            repeated = [rows[0], rows[1], dict(rows[2], object_id=2)]
            self.assertEqual(recover(dict(saved, allocations=repeated), 2)["net_amount"], Decimal("8982.28"))
            self.assertIsNone(recover(saved, 2, ("one.pdf", "two.pdf"))["net_amount"])
            for change in ({"invoice_number": "other"}, {"rounding_amount": "0.15"}, {"vat_amount": None},
                           {"allocations": rows[:2]}, {"allocation_basis": "net"},
                           {"allocations": [dict(rows[0], net_amount="4000"), *rows[1:]]},
                           {"allocations": [dict(rows[0], rounding_amount="0.25"), *rows[1:]]}):
                self.assertIsNone(recover(dict(saved, **change), 2)["net_amount"], change)
            fields["order_proposals"] = [{"order_id": "unmatched"}]
            self.assertIsNone(recover(saved, 2)["net_amount"])
            fields.pop("order_proposals")
            for invalid in ("Moms 25%", text + "\nMoms 12%", "Moms 25% 3 868,75 (15 470,00)"):
                page.pages = (invalid,)
                self.assertIsNone(recover(saved, 2)["net_amount"])
        self.assertTrue(all("net_amount" not in p for p in rows))

    def test_single_total_order_with_bank_column_and_even_tax_tie(self):
        from object_package_report import _invoice_share_totals
        rows = [dict(destination="object", object_id=i, gross_amount=amount)
                for i, amount in enumerate(("50.00", "55.00", "20.00"), 1)]
        saved = dict(_document(812, allocations=rows, net="100.02", vat="25.00", gross="125.00"),
                     rounding_amount="-0.02", object_allocation_indexes=[1])
        order = dict(order_id="X001", original_marker="Region", ambiguous=False,
                     project_code=None, net_amount="100.02", vat_amount=None)
        fields = dict(saved, amount_due="125.00", gross_amount="125.02", order_proposals=[order],
                      field_sources={k: [{"kind": "invoice_total"}] for k in (
                          "net_amount", "gross_amount", "amount_due", "vat_amount", "rounding_amount")})
        line = "Moms 25% 25,00 (100,02) IBAN SE00 0000 0000 0000 0000 0000 BIC TESTSESS"
        def verify(text=line, **changes):
            with patch("object_package_report.parse_invoice_pages", return_value=dict(fields, **changes)):
                return _invoice_share_totals([dict(attachment_index=0, text=text)], saved, {"id": 2})
        result, = verify()
        self.assertEqual((result["source_index"], result["net_amount"]), (1, "44.01"))
        for invalid in [dict(order, ambiguous=True), dict(order, project_code="P3000"),
                        dict(order, net_amount="70"), dict(order, vat_amount="24")]:
            self.assertIsNone(verify(order_proposals=[invalid]))
        self.assertIsNone(verify(order_proposals=[order, order]))
        for invalid in [line + " 12.50", line + "\nVAT 6%", line.replace("25,00", "25,01"),
                        line.replace("25%", "25,1%"), line.replace("IBAN", "Other")]:
            self.assertIsNone(verify(invalid))

    def test_negative_rounding_and_equal_weights_preserve_cents(self):
        from invoice_split_tax import proportional_split
        rows = [{"gross_amount": v} for v in ("37.30", "37.30", "37.30")]
        result = proportional_split("Moms 12% 12,00 (100,00)", rows, Decimal("100"), Decimal("12"),
                                    Decimal("-0.10"), Decimal("111.90"))
        self.assertEqual([p["rounding_amount"] for p in result], ["-0.04", "-0.03", "-0.03"])
        self.assertEqual(sum(Decimal(p["net_amount"]) for p in result), Decimal("100.00"))
        self.assertEqual(sum(Decimal(p["vat_amount"]) for p in result), Decimal("12.00"))

    def test_report_only_net_recovery_rejects_duplicate_gross_match(self):
        saved = _document(74, net=None, vat=None, gross="12.00", allocations=[{
            "object_id": 42, "destination": "object", "net_amount": None,
            "vat_amount": None, "gross_amount": "12.00",
        }])
        expenses, _ = collect_object_expenses([saved], 42)
        data = {"object": {"id": 42, "markning": "p1041"}, "expenses": expenses}
        duplicate_parts = [
            {"object_options": [{"id": 42}], "gross_amount": "12.00",
             "net_amount": "10.00", "vat_amount": "2.00", "rounding": "0.00"},
            {"object_options": [{"id": 42}], "gross_amount": "12.00",
             "net_amount": "10.00", "vat_amount": "2.00", "rounding": "0.00"},
        ]
        with patch(
            "object_package_report.extract_local_document",
            return_value=SimpleNamespace(pages=("original",), page_elements=((),), text="original"),
        ), patch(
            "object_package_report.verified_original_order_allocation_proposal",
            return_value=duplicate_parts,
        ):
            _recover_report_share_tax(data, {"client-74": ["original.pdf"]}, {})

        self.assertIsNone(expenses[0]["share"]["net_amount"])
        self.assertEqual(expenses[0]["net_recovery_status"], "no_unique_match")
        self.assertIn("найдено 2 одинаковых заказов", expenses[0]["net_recovery_error"])

    def test_report_only_net_recovery_explains_unmapped_original_marker(self):
        saved = _document(75, net=None, vat=None, gross="12.00", allocations=[{
            "object_id": 42, "destination": "object", "net_amount": None,
            "vat_amount": None, "gross_amount": "12.00",
        }])
        expenses, _ = collect_object_expenses([saved], 42)
        data = {"object": {"id": 42, "markning": "p1041"}, "expenses": expenses}
        unmapped_part = {
            "marker": "P1041", "object_options": [], "gross_amount": "12.00",
            "net_amount": "10.00", "vat_amount": "2.00", "rounding": "0.00",
        }
        with patch(
            "object_package_report.extract_local_document",
            return_value=SimpleNamespace(pages=("original",), page_elements=((),), text="original"),
        ), patch(
            "object_package_report.verified_original_order_allocation_proposal",
            return_value=[unmapped_part],
        ):
            _recover_report_share_tax(data, {"client-75": ["original.pdf"]}, {})

        self.assertEqual(expenses[0]["net_recovery_status"], "no_unique_match")
        self.assertIn(
            "Маркировка «p1041» найдена в оригинале, но не сопоставлена",
            expenses[0]["net_recovery_error"],
        )
        self.assertIsNone(saved["allocations"][0]["net_amount"])

    def test_package_keeps_original_pages_and_separates_work_ob_and_trip_totals(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "invoice.pdf"
            original = canvas.Canvas(str(source_pdf))
            for label in ("Original page one", "Original page two"):
                original.drawString(40, 740, label)
                original.showPage()
            original.save()
            source_image = root / "decision.png"
            Image.new("RGB", (80, 40), "white").save(source_image)
            original_hashes = {
                path: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (source_pdf, source_image)
            }

            first = _document(10, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": "10.00",
                 "vat_amount": "2.00", "gross_amount": "12.00", "rounding_amount": "0.00"},
                {"object_id": 42, "destination": "object", "net_amount": None,
                 "vat_amount": None, "gross_amount": None, "rounding_amount": None},
                {"object_id": 84, "destination": "object", "net_amount": "20.00",
                 "vat_amount": "4.00", "gross_amount": "24.00", "rounding_amount": "0.00"},
            ])
            second = _document(
                11, allocations=[{
                    "object_id": 42, "destination": "object", "net_amount": None,
                    "vat_amount": None, "gross_amount": "8.00",
                }], net=None, vat=None, gross="8.00",
            )
            second["document_type"] = "manual"
            missing = _document(12, currency="EUR", allocations=[{
                "object_id": 42, "destination": "object", "net_amount": None,
                "vat_amount": None, "gross_amount": "5.00",
            }], net=None, vat=None, gross="5.00")
            missing["has_original"] = False
            pending = _document(13, status="requires_review", allocations=[{
                "object_id": 42, "destination": "object", "gross_amount": "3.00",
            }], net=None, vat=None, gross="3.00")
            expenses, excluded = collect_object_expenses(
                [first, second, missing, pending], 42,
            )
            work_report = {
                "journal_rows": [
                    {"date": "2026-11-02", "employee": "Synthetic Worker", "comment": "Repair",
                     "hours": 8, "transport": None, "entry_type": "work", "sync_id": "work-1",
                     "hours_confirmed": 1, "invoiced": 0},
                    {"date": "2026-11-02", "employee": "Second Worker", "comment": "Install",
                     "hours": 6, "transport": 2, "entry_type": "work", "sync_id": "work-2",
                     "hours_confirmed": 1, "invoiced": 0},
                    {"date": "2026-11-02", "employee": "Synthetic Worker", "comment": "Evening",
                     "hours": 4, "transport": 0, "entry_type": "ob", "sync_id": "ob-1",
                     "hours_confirmed": 0, "invoiced": 0},
                    {"date": "2026-11-02", "employee": "Synthetic Worker", "comment": "Sick",
                     "hours": 3, "transport": 0, "entry_type": "sick", "sync_id": "sick-1"},
                ],
                "journal_segments": {
                    "ob-1": [{
                        "start_time": "2026-11-02 17:00", "end_time": "2026-11-02 19:00",
                        "hours": 2, "category": "weekday_early_evening",
                    }],
                },
                "prepared_rows": [{
                    "employee": "Synthetic Worker", "hours": 12, "without_ob_hours": 10,
                }, {
                    "employee": "Second Worker", "hours": 6, "without_ob_hours": 6,
                }],
                "cost_lines": [{
                    "label": "Arbete", "quantity": 16, "unit": "h", "rate": 500, "amount": 8000,
                }],
                "totals": {
                    "hours": 18, "without_ob_hours": 16, "ob_categories": {},
                    "known_subtotal": 8000, "invoice_total": 8000,
                },
                "warnings": [],
            }
            data = {
                "object": {
                    "name": "Badbacken", "markning": "p1022",
                    "company": "Renatur", "is_active": 0,
                },
                "period_label": "за весь объект; фактический диапазон данных 2026-11-02 — 2026-11-02",
                "generated_at": "2026-11-03 12:00",
                "customer_report": work_report,
                "include_customer_cost": True,
                "include_copies": True,
                "expenses": expenses,
                "excluded_expenses": excluded,
                "expense_snapshot_available": True,
                "incomplete_reasons": [],
            }
            data["attachment_mode"] = "original"
            target = root / "full-report.pdf"
            result = write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font, source_paths={
                    "client-10": [source_pdf],
                    "client-11": [source_image],
                },
            )
            reader = PdfReader(str(target))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)

            self.assertGreaterEqual(result["page_count"], 6)
            self.assertIn("Bygger och renoverar i Sthlm AB", text)
            self.assertIn("Архивный объект", text)
            self.assertIn("Промежуточный итог без НДС", text)
            self.assertNotIn("Работа и поездки вместе", text)
            self.assertIn("18,0 ч", text)
            self.assertIn("8,0 ч", text)
            self.assertIn("6,0 ч", text)
            self.assertIn("2,0 ч", text)
            self.assertIn("Second Worker", text)
            self.assertIn("Сумма поездок: Неизвестно", " ".join(text.split()))
            self.assertIn("12,00 SEK (известная часть; неполно)", text)
            self.assertIn("20,00 SEK (известная часть; итог неполон)", text)
            self.assertIn("5,00 EUR", text)
            self.assertNotIn("EUR: 5,00 EUR", text)
            self.assertIn("2026-11-02", text)
            self.assertIn("Поездки", text)
            self.assertIn("Часы подтверждены", text)
            self.assertIn("Приложение 1", text)
            self.assertIn("Копия отсутствует или неполна", text)
            self.assertIn("Original page one", text)
            self.assertIn("Original page two", text)
            self.assertIn("не включённые", text.casefold())
            self.assertNotIn("Sick", text)
            self.assertNotIn("зарплата", text.casefold())
            self.assertEqual(len(reader.outline), 3)
            for path, digest in original_hashes.items():
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            self.assertTrue(result["incomplete_reasons"])

    def test_swedish_cover_shows_object_shares_travel_rates_and_source_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            originals = {}
            source_paths = {}
            originals_by_invoice = {
                "client-30": [
                    ("order 8782530-01", "Sälj.ordnr: 8782530-01", "Proj. nr: P1040"),
                ],
                "client-31": [
                    ("order 8781867-01", "Sälj.ordnr: 8781867-01", "Proj. nr: P1040"),
                    ("order detail", "Sälj.ordnr: 8781867-01", "Proj. nr: P1040"),
                    ("terms", "Terms and conditions", ""),
                ],
                "client-32": [
                    ("order 8779738-01", "Sälj.ordnr: 8779738-01", "Proj. nr: P1040"),
                    ("order detail", "Sälj.ordnr: 8779738-01", "Proj. nr: P1040"),
                ],
            }
            for key, pages in originals_by_invoice.items():
                source = root / f"{key}.pdf"
                output = canvas.Canvas(str(source))
                for label, order, project in pages:
                    output.drawString(40, 740, label)
                    output.drawString(40, 720, order)
                    if project:
                        output.drawString(40, 700, project)
                    output.showPage()
                output.save()
                originals[source] = hashlib.sha256(source.read_bytes()).hexdigest()
                source_paths[key] = [source]

            first = _document(30, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": "641.92",
                 "vat_amount": "160.48", "gross_amount": "802.45",
                 "rounding_amount": "0.05"},
                {"object_id": 84, "destination": "object", "net_amount": "2992.00",
                 "vat_amount": "748.00", "gross_amount": "3740.55",
                 "rounding_amount": "0.00"},
            ], gross="4543.00")
            second = _document(31, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": None,
                 "vat_amount": None, "gross_amount": "3489.34",
                 "rounding_amount": None},
                {"object_id": 84, "destination": "object", "net_amount": "939.73",
                 "vat_amount": "234.93", "gross_amount": "1174.66",
                 "rounding_amount": "0.00"},
            ], net=None, vat=None, gross="4664.00")
            third = _document(32, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": "9167.88",
                 "vat_amount": "2291.99", "gross_amount": "11459.87",
                 "rounding_amount": "0.00"},
                {"object_id": 84, "destination": "object", "net_amount": "100000.00",
                 "vat_amount": "25000.00", "gross_amount": "128169.90",
                 "rounding_amount": "0.23"},
            ], net="109167.88", vat="27291.99", gross="139629.77")
            third["allocation_basis"] = "net"
            third["amount_due"] = "139630.00"
            third["rounding_amount"] = "0.23"
            for document in (first, second, third):
                document["expense_category"] = "Материалы"
            expenses, excluded = collect_object_expenses([first, second, third], 42)

            report = {
                "journal_rows": [
                    {"date": "2026-11-02", "employee": "Worker", "comment": "",
                     "hours": 1, "transport": 2, "entry_type": "work", "sync_id": "w1",
                     "hours_confirmed": 1, "invoiced": 0},
                    {"date": "2026-11-03", "employee": "Worker", "comment": "",
                     "hours": 1, "transport": 1, "entry_type": "work", "sync_id": "w2",
                     "hours_confirmed": 1, "invoiced": 0},
                ],
                "journal_segments": {},
                "prepared_rows": [],
                "cost_lines": [
                    {"label": "Arbete", "quantity": 2, "unit": "h",
                     "rate": 480, "amount": 960},
                    {"label": "Resa", "quantity": 2, "unit": "st",
                     "rate": 450, "amount": 900},
                    {"label": "Resa", "quantity": 1, "unit": "st",
                     "rate": 500, "amount": 500},
                ],
                "totals": {
                    "work_amount": 960, "ob_amount": 0, "transport_amount": 1400,
                    "known_subtotal": 2360, "invoice_total": 2360,
                },
                "warnings": [],
            }
            data = {
                "language": "sv",
                "object": {"name": "Storholmenvagen 42 Staffan Bathroom",
                           "markning": "p1040", "company": "Staffan", "is_active": 1},
                "customer_name": "Staffan",
                "period_label": "2026-11-02 — 2026-11-03",
                "generated_at": "2026-11-15 12:00",
                "customer_report": report,
                "journal_translations": {},
                "include_customer_cost": True,
                "include_copies": True,
                "expenses": expenses,
                "excluded_expenses": excluded,
                "expense_snapshot_available": True,
                "incomplete_reasons": [],
            }
            data["attachment_mode"] = "original"
            target = root / "p1040-report.pdf"
            write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
                source_paths=source_paths,
            )
            reader = PdfReader(str(target))
            first_page = reader.pages[0].extract_text()
            journal_page = reader.pages[1].extract_text()
            text = "\n".join(page.extract_text() or "" for page in reader.pages)

            self.assertIn("Bygger och renoverar i Sthlm AB", first_page)
            self.assertIn("Arbete", first_page)
            self.assertIn("960,00 SEK", first_page)
            self.assertNotIn("SEK: 15 751,66 SEK", first_page)
            self.assertIn("Totalt resor: 3 st", first_page)
            self.assertIn(
                "Summa resor: 1 400,00 SEK exkl. moms",
                " ".join(first_page.split()),
            )
            normalized_first_page = " ".join(first_page.split())
            self.assertIn("2 st × 450,00 SEK", normalized_first_page)
            self.assertIn("1 st × 500,00 SEK", normalized_first_page)
            self.assertIn("Arbetsjournal", journal_page)
            self.assertNotIn("Arbetsjournal", first_page)
            self.assertIn("2026-11-02", journal_page)
            self.assertIn("15 751,66 SEK", text)
            self.assertIn("Känd nettodel: 9 809,80 SEK", text)
            self.assertIn("inte en fullständig nettosumma", " ".join(text.split()))
            self.assertIn("På detta objekt: 3 489,34 SEK", text)
            self.assertIn("På detta objekt: 11 459,87 SEK", text)
            self.assertIn("Leverantörens fullständiga fakturabelopp: 4 664,00 SEK", text)
            self.assertIn("Leverantörens fullständiga fakturabelopp: 139 630,00 SEK", text)
            self.assertIn("Fakturan omfattar inköp för flera objekt", text)
            self.assertIn("original 1 s. 1, 2", text)
            self.assertNotRegex(text, r"[\u0400-\u04ff]")
            for path, digest in originals.items():
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            for pages in originals_by_invoice.values():
                for label, *_ in pages:
                    self.assertIn(label, text)

    def test_materials_without_reliable_item_description_use_neutral_fallback(self):
        self.assertEqual(
            _expense_description({"expense_category": "Материалы"}, "p1040"),
            "Objektets fördelade kostnad; artikelspecifikation saknas.",
        )

    def test_net_basis_supplier_total_stays_unknown_without_due_or_rounding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "invoice.pdf"
            output = canvas.Canvas(str(source))
            output.drawString(40, 740, "Invoice")
            output.save()

            document = _document(33, allocations=[{
                "object_id": 42, "destination": "object", "net_amount": "80.00",
                "vat_amount": "20.00", "gross_amount": "100.00",
            }], net="80.00", vat="20.00", gross="100.00")
            document.update(
                allocation_basis="net", amount_due=None, rounding_amount=None,
                expense_category="Материалы",
            )
            expenses, excluded = collect_object_expenses([document], 42)
            data = {
                "language": "sv",
                "object": {"name": "Testobjekt", "markning": "p1040",
                           "company": "Staffan", "is_active": 1},
                "customer_name": "Staffan",
                "period_label": "2026-11-02 — 2026-11-02",
                "generated_at": "2026-11-15 12:00",
                "customer_report": {
                    "journal_rows": [], "journal_segments": {}, "cost_lines": [],
                    "totals": {
                        "work_amount": 0, "ob_amount": 0, "transport_amount": 0,
                        "known_subtotal": 0, "invoice_total": 0,
                    },
                    "warnings": [],
                },
                "journal_translations": {},
                "include_customer_cost": False,
                "include_copies": True,
                "expenses": expenses,
                "excluded_expenses": excluded,
                "expense_snapshot_available": True,
                "incomplete_reasons": [],
            }
            target = root / "unknown-invoice-total.pdf"
            write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
                source_paths={"client-33": [source]},
            )
            text = "\n".join(
                page.extract_text() or "" for page in PdfReader(str(target)).pages
            )

        self.assertIn("På detta objekt: 100,00 SEK", text)
        self.assertIn("Leverantörens fullständiga fakturabelopp: Okänt", text)

    def test_long_object_names_and_journal_rows_flow_across_pages(self):
        long_name = (
            "Storholmenvagen 42 Staffan Bathroom renovation and plumbing replacement "
            "for the north-facing apartment and shared utility room"
        )
        rows = [
            {
                "date": "2026-11-02", "employee": f"Worker {index:02d}", "comment": "",
                "hours": 1, "transport": 0, "entry_type": "work",
                "sync_id": f"shift-{index:02d}", "hours_confirmed": 1, "invoiced": 0,
            }
            for index in range(45)
        ]
        data = {
            "language": "sv",
            "object": {"name": long_name, "markning": "p1040",
                       "company": "Staffan", "is_active": 1},
            "customer_name": "Staffan",
            "period_label": "2026-11-02 — 2026-11-02",
            "generated_at": "2026-11-15 12:00",
            "customer_report": {
                "journal_rows": rows,
                "journal_segments": {},
                "cost_lines": [],
                "totals": {
                    "work_amount": 21600, "ob_amount": 0, "transport_amount": 0,
                    "known_subtotal": 21600, "invoice_total": 21600,
                },
                "warnings": [],
            },
            "journal_translations": {
                f"shift-{index:02d}": (
                    f"Renovering av badrum och installation av rördel "
                    f"för arbetsmoment {index:02d}"
                )
                for index in range(45)
            },
            "include_customer_cost": False,
            "include_copies": False,
            "expenses": [],
            "expense_snapshot_available": True,
            "incomplete_reasons": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "long-report.pdf"
            result = write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
            )
            reader = PdfReader(str(target))
            pages = [page.extract_text() or "" for page in reader.pages]
            text = "\n".join(pages)

        self.assertGreaterEqual(result["page_count"], 4)
        self.assertIn(long_name, " ".join(pages[0].split()))
        self.assertIn("Arbetsjournal", pages[1])
        self.assertIn("Worker 44", text)
        self.assertGreaterEqual(text.count("Arbetsbeskrivning"), 2)

    def test_unknown_date_is_excluded_from_period_without_assuming_zero(self):
        document = _document(
            20, date="", allocations=[{
                "object_id": 42, "destination": "object", "net_amount": None,
                "vat_amount": None, "gross_amount": "8.00",
            }], net=None, vat=None, gross="8.00",
        )
        inside = _document(21, date="2026-11-30", allocations=[{
            "object_id": 42, "destination": "object", "gross_amount": "5.00",
        }], net=None, vat=None, gross="5.00")
        outside = _document(22, date="2026-10-31", allocations=[{
            "object_id": 42, "destination": "object", "gross_amount": "3.00",
        }], net=None, vat=None, gross="3.00")
        included, excluded = collect_object_expenses(
            [document, inside, outside], 42, "2026-11-01", "2026-11-30",
        )
        self.assertEqual([item["id"] for item in included], [21])
        self.assertEqual(len(excluded), 1)
        self.assertIn("Дата неизвестна", excluded[0]["excluded_reason"])
        self.assertEqual(collect_object_expenses([], 42, "2026-11-01", "2026-11-30"), ([], []))

    def test_swedish_draft_uses_translations_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "invoice.pdf"
            original = canvas.Canvas(str(source))
            for label in ("Original page one", "Original page two"):
                original.drawString(40, 740, label)
                original.showPage()
            original.save()
            original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            document = _document(10, allocations=[{
                "object_id": 42, "destination": "object", "net_amount": "10.00",
                "vat_amount": "2.00", "gross_amount": "12.00", "rounding_amount": "0.00",
            }])
            document["document_type"] = "manual"
            document["expense_category"] = "Прочие расходы"
            expenses, excluded = collect_object_expenses([document], 42)
            data = {
                "language": "sv",
                "object": {"name": "Badbacken", "markning": "p1022",
                           "company": "Privat", "is_active": 1},
                "period_label": "за весь объект; фактический диапазон данных 2026-11-02 — 2026-11-02",
                "generated_at": "2026-11-03 12:00",
                "customer_report": {
                    "journal_rows": [
                        {"date": "2026-11-02", "employee": "Worker", "comment": "Монтаж",
                         "hours": 8, "transport": 0, "entry_type": "work", "sync_id": "one",
                         "hours_confirmed": 0, "invoiced": 0},
                        {"date": "2026-11-02", "employee": "Worker", "comment": "",
                         "hours": 2, "transport": 0, "entry_type": "work", "sync_id": "two",
                         "hours_confirmed": 1, "invoiced": 0},
                        {"date": "2026-11-02", "employee": "Worker", "comment": "Неясное",
                         "hours": 1, "transport": 0, "entry_type": "work", "sync_id": "three",
                         "hours_confirmed": 0, "invoiced": 0},
                    ],
                    "journal_segments": {},
                    "prepared_rows": [{"employee": "Worker", "without_ob_hours": 11}],
                    "cost_lines": [],
                    "totals": {"without_ob_hours": 11, "invoice_total": 0},
                    "warnings": ["Число поездок неизвестно; расчёт клиенту неполный."],
                },
                "journal_translations": {"one": "Montering"},
                "include_customer_cost": True, "include_copies": True,
                "expenses": expenses, "excluded_expenses": excluded,
                "expense_snapshot_available": True,
                "incomplete_reasons": [
                    "Не включено в расходы документов, требующих проверки или подтверждения: 2.",
                    "Число поездок в части рабочих записей неизвестно.",
                ],
            }
            target = root / "draft.pdf"
            result = write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
                source_paths={"client-10": [source]},
            )
            reader = PdfReader(str(target))
            generated_text = "\n".join(
                page.extract_text() or "" for page in reader.pages[:-2]
            )
            self.assertIn("UTKAST", generated_text)
            self.assertNotIn("Beställare:", generated_text)
            self.assertIn("Montering", generated_text)
            self.assertIn("Arbetsbeskrivning saknas", generated_text)
            self.assertIn(
                "Svensk översättning saknas",
                " ".join(generated_text.split()),
            )
            self.assertIn("Ej bekräftad", generated_text)
            self.assertIn("Antal arbetsposter med obekräftade timmar: 2", generated_text)
            self.assertIn("Manuellt registrerat dokument", generated_text)
            self.assertIn("Dokument som behöver granskas", generated_text)
            self.assertNotIn("manual", generated_text)
            self.assertNotRegex(generated_text, r"[\u0400-\u04ff]")
            self.assertEqual(result["page_count"], len(reader.pages))
            self.assertIn("Original page one", reader.pages[-2].extract_text())
            self.assertIn("Original page two", reader.pages[-1].extract_text())
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), original_hash)

    def test_swedish_customer_name_is_optional_without_forcing_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            data = {
                "language": "sv", "object": {"name": "Objekt", "company": "Privat"},
                "generated_at": "2026-11-03 12:00", "period_label": "2026-11-02",
                "customer_report": {
                    "journal_rows": [{
                        "date": "2026-11-02", "employee": "Worker", "comment": "Монтаж",
                        "hours": 8, "transport": 0, "entry_type": "work",
                        "sync_id": "one", "hours_confirmed": 1, "invoiced": 0,
                    }],
                    "journal_segments": {},
                    "prepared_rows": [{"employee": "Worker", "without_ob_hours": 8}],
                    "totals": {"without_ob_hours": 8}, "warnings": [],
                },
                "journal_translations": {"one": "Montering"},
                "include_customer_cost": False, "include_copies": False,
                "expenses": [], "expense_snapshot_available": True, "incomplete_reasons": [],
            }
            target = Path(directory) / "report.pdf"
            result = write_object_report_package(
                target, data, font=self.font, bold_font=self.bold_font,
            )
            text = "\n".join(page.extract_text() or "" for page in PdfReader(target).pages)
            self.assertNotIn("Beställare:", text)
            self.assertNotIn("UTKAST", text)
            self.assertIn("0,00 SEK", text)
            self.assertIn("Inga bekräftade kostnadsfördelningar hittades", text)
            self.assertEqual(result["incomplete_reasons"], [])
            self.assertIn("Montering", text)

    def test_object_card_report_task_builds_pdf_with_work_rows_and_unknown_trips(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            app = importlib.import_module("app")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "original.pdf"
            original = canvas.Canvas(str(source_pdf))
            original.drawString(40, 740, "Original invoice page")
            original.save()
            document = _document(10, allocations=[
                {"object_id": 42, "destination": "object", "net_amount": "10.00",
                 "vat_amount": "2.00", "gross_amount": "12.00"},
                {"object_id": 84, "destination": "object", "net_amount": "20.00",
                 "vat_amount": "4.00", "gross_amount": "24.00"},
            ])
            object_row = {
                "id": 42, "server_id": 42, "sync_id": "object-42",
                "name": "Badbacken", "markning": "p1022", "company": "Test",
            }
            options = {
                "all_period": True, "date_from": None, "date_to": None,
                "include_copies": True, "include_customer_cost": True,
            }
            for transport in (None, 1):
                with self.subTest(transport=transport):
                    work_report = {
                        "journal_rows": [
                            {"date": "2026-11-02", "employee": "Worker", "comment": "Work",
                             "hours": 8, "transport": transport, "entry_type": "work",
                             "sync_id": "shift-1", "hours_confirmed": 1, "invoiced": 0},
                            {"date": "2026-11-02", "employee": "Worker", "comment": "Sick",
                             "hours": 2, "transport": None, "entry_type": "sick"},
                        ],
                        "journal_segments": {}, "prepared_rows": [], "cost_lines": [],
                        "totals": {"hours": 8, "without_ob_hours": 8, "ob_categories": {},
                                   "known_subtotal": 4000, "invoice_total": 4000},
                        "warnings": [],
                    }
                    completions = []
                    controller = SimpleNamespace(
                        object_full_report_button=Mock(),
                        statusBar=lambda: SimpleNamespace(showMessage=Mock()),
                        _on_full_object_report_progress=lambda *_args: None,
                        _on_full_object_report_ready=lambda *args: completions.append(args),
                        _object_work_history_range=lambda *_args: (
                            ("2026-11-02", "2026-11-02"), 0, ""
                        ),
                        _expense_document_snapshot=lambda *_args, **_kwargs: ([document], True),
                        collect_invoice_report=lambda **_kwargs: work_report,
                        _prepare_invoice_view=lambda report: report,
                        _download_object_report_originals=lambda *_args: (
                            {"client-10": [source_pdf]}, {}
                        ),
                    )
                    controller._reserve_object_report_path = lambda *args: (
                        app.SmartReportApp._reserve_object_report_path(controller, *args)
                    )
                    controller._build_full_object_package = lambda *args: (
                        app.SmartReportApp._build_full_object_package(controller, *args)
                    )
                    controller._finish_full_object_package = lambda *args: (
                        app.SmartReportApp._finish_full_object_package(controller, *args)
                    )
                    pool = SimpleNamespace(start=lambda task: task.run())
                    with patch.object(app, "fetch_all_expense_documents", return_value=[document]) as registry, \
                            patch.object(app, "request_expense_api", return_value={"members": {}}) as billing, \
                            patch.object(app, "REPORTS_DIR", str(root)), \
                            patch.object(app, "DEFAULT_FONT", self.font), \
                            patch.object(app, "DEFAULT_FONT_BOLD", self.bold_font), \
                            patch.object(app.QThreadPool, "globalInstance", return_value=pool):
                        app.SmartReportApp._start_full_object_report(controller, object_row, options)
                        registry.assert_called_once_with(None, None, object_id=42)
                        billing.assert_called_once_with("GET", "/api/customer-invoices", params={"object_id": 42})

                    self.assertEqual(len(completions), 1)
                    _, result, error = completions[0]
                    self.assertEqual(error, "")
                    text = "\n".join(
                        page.extract_text() or "" for page in PdfReader(result["path"]).pages
                    )
                    self.assertIn("Badbacken", text)
                    self.assertIn("8,0 ч", text)
                    self.assertIn("12,00", text)
                    self.assertNotIn("Original invoice page", text)
                    self.assertIn("Детализация товаров недоступна", text)
                    self.assertIn("INV-10", result["attachment_review"])
                    self.assertNotIn("Sick", text)
                    self.assertEqual(work_report["totals"]["invoice_total"] is None, transport is None)
                    self.assertEqual(
                        any("поездок" in reason.lower() for reason in result["incomplete_reasons"]),
                        transport is None,
                    )
                    if transport == 1:
                        swedish_options = dict(
                            options, language="sv", customer_name="Test",
                            review_note="Kontrollera avrundningen.",
                        )
                        with patch.object(app, "fetch_all_expense_documents", return_value=[document]), \
                                patch.object(app, "request_expense_api", return_value={"members": {}}):
                            review = controller._build_full_object_package(
                                object_row, swedish_options, lambda _message: None,
                            )
                        self.assertNotIn("path", review)
                        controller.table_objects = Mock()
                        controller.table_objects.currentRow.return_value = 0
                        controller.table_objects.item.return_value.data.return_value = 42
                        controller._object_package_request_id = 7
                        dialog = Mock()
                        dialog.exec.return_value = app.QDialog.DialogCode.Accepted
                        dialog.translations = {"shift-1": "Arbete"}
                        completions.clear()
                        with patch.object(app, "DB_FILE", str(root / "translations.db")), \
                                patch.object(app, "JournalTranslationDialog", return_value=dialog), \
                                patch.object(app, "REPORTS_DIR", str(root)), \
                                patch.object(app, "DEFAULT_FONT", self.font), \
                                patch.object(app, "DEFAULT_FONT_BOLD", self.bold_font), \
                                patch.object(app.QThreadPool, "globalInstance", return_value=pool):
                            app.SmartReportApp._on_full_object_report_ready(controller, 7, review, "")
                        self.assertEqual(len(completions), 1)
                        _, swedish_result, error = completions[0]
                        self.assertEqual(error, "")
                        swedish_text = "\n".join(
                            page.extract_text() or ""
                            for page in PdfReader(swedish_result["path"]).pages
                        )
                        self.assertIn("Beställare: Test", swedish_text)
                        self.assertIn("Arbete", swedish_text)
                        self.assertIn("Kontrollera avrundningen.", swedish_text)
                        self.assertIn("UTKAST", swedish_text)
                        self.assertIn(
                            "Summa resor: Okänt",
                            " ".join(swedish_text.split()),
                        )
                        self.assertNotIn("Original invoice page", swedish_text)
                        self.assertIn("Artikelspecifikation saknas", swedish_text)
                        self.assertFalse(Path(swedish_result["path"]).is_relative_to(root))
                        with patch("report_archive_ui.preview_full_report") as preview:
                            app.SmartReportApp._on_full_object_report_ready(controller, 7, swedish_result, "")
                        preview.assert_called_once_with(controller, swedish_result)


class ExpensePaginationTests(unittest.TestCase):
    def test_repeat_report_reuses_only_verified_current_attachments(self):
        from report_originals import ReportOriginalCache, download_originals

        payload = b"example document"
        digest = hashlib.sha256(payload).hexdigest()
        documents = [{"id": i, "attachments": [{"id": i, "original_name": "copy.pdf", "sha256": digest}]}
                     for i in range(1, 16)]
        cache = ReportOriginalCache()
        response = Mock(content=payload, headers={})
        with tempfile.TemporaryDirectory() as folder, patch("requests.get", return_value=response) as get:
            def run(token):
                return download_originals(documents, folder, lambda _: None, "https://example.invalid",
                                          {"Authorization": token}, cache)

            first, errors = run("one")
            self.assertFalse(errors)
            self.assertEqual(get.call_count, 15)
            repeated, errors = run("one")
            self.assertFalse(errors)
            self.assertEqual(list(first), list(repeated))
            self.assertEqual(get.call_count, 15)
            self.assertTrue(all(paths[0].read_bytes() == payload for paths in repeated.values()))
            documents[0]["attachments"][0]["sha256"] = "0" * 64
            documents[1]["attachments"][0].pop("sha256")
            sources, errors = run("one")
            self.assertEqual(get.call_count, 17)
            self.assertEqual(sources["1"], [])
            self.assertIn("SHA-256", errors["1"])
            run("two")
            self.assertEqual(get.call_count, 32)

    def test_client_fetches_all_pages_and_rejects_changing_snapshot(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            app = importlib.import_module("app")
        pages = [
            {"documents": [{"id": 1}, {"id": 2}], "total": 3, "offset": 0,
             "limit": 2, "has_more": True},
            {"documents": [{"id": 3}], "total": 3, "offset": 2,
             "limit": 2, "has_more": False},
        ]
        with patch.object(app, "EXPENSE_DOCUMENT_PAGE_SIZE", 2), \
                patch.object(app, "request_expense_api", side_effect=pages):
            documents = app.fetch_all_expense_documents("2026-11-01", "2026-11-30")
        self.assertEqual([document["id"] for document in documents], [1, 2, 3])

        changed_pages = [
            pages[0],
            {"documents": [{"id": 3}], "total": 4, "offset": 2,
             "limit": 2, "has_more": True},
        ]
        with patch.object(app, "EXPENSE_DOCUMENT_PAGE_SIZE", 2), \
                patch.object(app, "request_expense_api", side_effect=changed_pages):
            with self.assertRaisesRegex(RuntimeError, "изменился"):
                app.fetch_all_expense_documents()

    def test_profile_originals_are_rejected_when_sha256_does_not_match(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            app = importlib.import_module("app")
        with tempfile.TemporaryDirectory() as directory:
            local_copy = Path(directory) / "copy.pdf"
            local_copy.write_bytes(b"not the registered original")
            document = {
                "client_id": "client-profile",
                "local_attachment_paths": [str(local_copy)],
                "attachments": [{"sha256": "0" * 64}],
            }
            sources, errors = app.SmartReportApp._download_object_report_originals(
                SimpleNamespace(), [document], directory, lambda _message: None,
            )
        self.assertEqual(sources["client-profile"], [])
        self.assertIn("SHA-256", errors["client-profile"])

    def test_work_history_marks_only_unsynced_shifts_in_selected_period(self):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            app = importlib.import_module("app")
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE objects (id INTEGER, sync_id TEXT, company TEXT, name TEXT, markning TEXT);
            CREATE TABLE shifts (sync_id TEXT, company TEXT, object_name TEXT, entry_type TEXT, date TEXT);
            CREATE TABLE shift_sync_outbox (sync_id TEXT, state TEXT);
            INSERT INTO objects VALUES (42, 'object-42', 'Renatur', 'Badbacken', 'p1022');
            INSERT INTO shifts VALUES ('shift-1', 'Renatur', 'Badbacken', 'work', '2026-11-02');
            INSERT INTO shifts VALUES ('shift-2', 'Renatur', 'Badbacken', 'ob', '2026-10-25');
            INSERT INTO shift_sync_outbox VALUES ('shift-1', 'pending');
            INSERT INTO shift_sync_outbox VALUES ('shift-1', 'conflict');
            INSERT INTO shift_sync_outbox VALUES ('shift-2', 'blocked');
        """)
        connection.commit()
        with patch.object(app, "get_db_connection", return_value=connection), \
                patch.object(app, "invoice_object_names", return_value=["Badbacken"]):
            result = app.SmartReportApp._object_work_history_range(
                SimpleNamespace(), {
                    "id": 42, "sync_id": "object-42",
                }, "2026-11-01", "2026-11-30",
            )
        self.assertEqual(result[0], ("2026-10-25", "2026-11-02"))
        self.assertEqual(result[1], 1)
        self.assertEqual(set(result[2].split(",")), {"pending", "conflict"})

