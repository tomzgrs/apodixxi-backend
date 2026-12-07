"""Store VAT recognition and receipt-save coverage using isolated server definitions."""
import ast
import asyncio
import base64
from pathlib import Path
import re
import io
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from urllib.parse import urlparse
import unittest
from unittest.mock import AsyncMock


SERVER = Path(__file__).resolve().parents[1] / "server.py"
AVIN_VAT = "094057041"
IVIEW_URL = "https://www.iview.gr/EL094057041-123-ABCDEF"
MYDATA_XML = f"""<InvoicesDoc>
  <invoice>
    <issuer><vatNumber>{AVIN_VAT}</vatNumber><name>AVIN OIL Α.Ε.</name></issuer>
    <invoiceHeader><issueDate>2026-12-01</issueDate></invoiceHeader>
    <invoiceDetails><itemDescr>Αμόλυβδη</itemDescr><quantity>1</quantity>
      <netValue>10</netValue><vatAmount>2.40</vatAmount></invoiceDetails>
    <invoiceSummary><totalGrossValue>12.40</totalGrossValue></invoiceSummary>
  </invoice>
</InvoicesDoc>"""
SKLAVENITIS_MYDATA_FIXTURE = (
    Path(__file__).parent / "fixtures" / "store_receipts" / "mydata_sklavenitis.xml"
)


class ImportErrorResponse(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class _Tag:
    def __init__(self, text):
        self.text = text

    def get_text(self, *args, **kwargs):
        return self.text


class _MinimalSoup:
    """Only implements the ID lookups used by parse_iview_receipt."""
    def __init__(self, html):
        self.tags = {}
        for element_id in ("company_name", "company_afm"):
            match = re.search(
                rf'<[^>]*id=["\']{element_id}["\'][^>]*>(.*?)</[^>]+>',
                html,
                re.IGNORECASE | re.DOTALL,
            )
            if match:
                self.tags[element_id] = _Tag(match.group(1).strip())

    def find(self, id=None, **kwargs):
        return self.tags.get(id)


class _SavedReceipt:
    def __init__(self, device_id, **fields):
        self.fields = {"id": "test-receipt-id", "device_id": device_id, **fields}

    def dict(self):
        return dict(self.fields)


def load_definitions():
    names = {
        "get_store_name_from_vat",
        "detect_store_brand",
        "get_clean_store_name",
        "find_known_store_vats",
        "find_known_store_vat",
        "find_afm_in_text",
        "resolve_store_vat",
        "parse_greek_number",
        "parse_mydata_xml",
        "parse_iview_receipt",
        "parse_peppol_xml",
        "_parse_entersoft_items_from_text",
        "parse_webview_extracted",
        "_parse_epsilon_pdf_items",
        "parse_epsilon_pdf_receipt",
        "detect_provider",
        "import_receipt_from_url",
        "import_receipt_from_xml",
        "import_receipt_from_webview",
        "import_receipt_from_epsilon_pdf",
    }
    constants = {}
    selected = []
    for node in ast.parse(SERVER.read_text(encoding="utf-8")).body:
        targets = (
            node.targets if isinstance(node, ast.Assign)
            else [node.target] if isinstance(node, ast.AnnAssign)
            else []
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id in {
                "STORE_VAT_MAPPING", "APPROVED_VAT_MAPPING", "STORE_BRAND_KEYWORDS",
                "_ENT_NUM_RE", "_ENT_VAT_RE",
            }:
                if target.id in {"_ENT_NUM_RE", "_ENT_VAT_RE"}:
                    # Compile the parser's module-level regular expressions.
                    constants[target.id] = re.compile(ast.literal_eval(node.value.args[0]))
                else:
                    constants[target.id] = ast.literal_eval(node.value)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            if node.name.startswith("import_receipt_from_"):
                node.args.defaults = []
            selected.append(node)

    if {node.name for node in selected} != names:
        raise AssertionError("AVIN test harness needs updating after server definitions change.")

    namespace = {
        "re": re,
        "ET": ET,
        "HTTPException": ImportErrorResponse,
        "BeautifulSoup": lambda html, parser: _MinimalSoup(html),
        "urlparse": urlparse,
        "logger": SimpleNamespace(info=lambda *args, **kwargs: None,
                                  warning=lambda *args, **kwargs: None,
                                  error=lambda *args, **kwargs: None),
        "URLImportInput": object,
        "UploadFile": object,
        "WebViewExtractedData": object,
        "EpsilonPdfImportInput": object,
        "base64": base64,
        "io": io,
        **constants,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SERVER), "exec"), namespace)
    return namespace


def fake_receipt_store():
    return SimpleNamespace(
        find_one=AsyncMock(return_value=None),
        insert_one=AsyncMock(),
        update_one=AsyncMock(),
    )


class AvinVatRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.ns = load_definitions()

    def test_known_avin_vat_wins_over_a_misread_issuer_and_accepts_spaces(self):
        resolve = self.ns["resolve_store_vat"]
        self.assertEqual(resolve("Α.Φ.Μ.: 094 057 041", "123456789"), AVIN_VAT)
        self.assertEqual(self.ns["find_known_store_vat"]("Εκδότης 094 057 041"), AVIN_VAT)

    def test_decimal_amounts_are_not_joined_into_a_fake_vat(self):
        self.assertEqual(self.ns["find_known_store_vat"]("0,94 0,57 0,41"), "")

    def test_epsilon_docviewer_is_routed_to_webview_import(self):
        url = "https://epsilondigital-3rd.epsilonnet.gr/DocViewer/sample-receipt"
        self.assertEqual(self.ns["detect_provider"](url), "epsilon_digital")

    def test_mydata_xml_resolves_avin_from_issuer_vat(self):
        receipt = self.ns["parse_mydata_xml"](MYDATA_XML)
        self.assertEqual(receipt["store_vat"], AVIN_VAT)
        self.assertEqual(receipt["store_name"], "AVIN")
        self.assertEqual(receipt["total"], 12.40)

    def test_iview_uses_avin_vat_even_when_page_contains_legal_name(self):
        html = (
            '<div id="company_name">AVIN OIL Α.Ε.</div>'
            f'<div id="company_afm">EL{AVIN_VAT}</div>'
        )
        receipt = self.ns["parse_iview_receipt"](html, MYDATA_XML, IVIEW_URL)
        self.assertEqual(receipt["store_name"], "AVIN")
        self.assertEqual(receipt["store_vat"], AVIN_VAT)

    def test_import_url_saves_avin_from_iview(self):
        parsed_receipt = self.ns["parse_iview_receipt"](
            f'<div id="company_name">AVIN OIL Α.Ε.</div>'
            f'<div id="company_afm">EL{AVIN_VAT}</div>',
            MYDATA_XML,
            IVIEW_URL,
        )
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            detect_provider=lambda _url: "iview",
            fetch_iview_invoice=AsyncMock(return_value=parsed_receipt),
            apply_personal_store_mapping=AsyncMock(),
            get_personal_vat_mapping=AsyncMock(return_value={}),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        input_data = SimpleNamespace(url=IVIEW_URL, device_id="test-device", force_import=False)
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(self.ns["import_receipt_from_url"](input_data, user))
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_name"], "AVIN")
        self.assertEqual(saved["store_vat"], AVIN_VAT)
        self.assertEqual(saved["receipt_url"], IVIEW_URL)

    def test_xml_upload_saves_avin(self):
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            apply_personal_store_mapping=AsyncMock(),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        uploaded = SimpleNamespace(read=AsyncMock(return_value=MYDATA_XML.encode("utf-8")))
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(
            self.ns["import_receipt_from_xml"]("test-device", uploaded, user)
        )
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_name"], "AVIN")
        self.assertEqual(saved["store_vat"], AVIN_VAT)

    def test_xml_upload_saves_mapped_store_name_from_anonymized_fixture(self):
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            apply_personal_store_mapping=AsyncMock(),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        uploaded = SimpleNamespace(
            read=AsyncMock(return_value=SKLAVENITIS_MYDATA_FIXTURE.read_bytes())
        )
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(
            self.ns["import_receipt_from_xml"]("test-device", uploaded, user)
        )
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_name"], "ΣΚΛΑΒΕΝΙΤΗΣ")
        self.assertEqual(saved["store_vat"], "800764388")

    def test_webview_import_saves_avin_from_vat_hint_without_raw_text_vat(self):
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            apply_personal_store_mapping=AsyncMock(),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        input_data = SimpleNamespace(
            raw_text="Απόδειξη καυσίμων",
            items=[{"description": "Αμόλυβδη", "quantity": 1, "total": 12.40}],
            store_name="",
            store_vat=AVIN_VAT,
            url="https://example.invalid/receipt",
            found_final_total=12.40,
            device_id="test-device",
        )
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(
            self.ns["import_receipt_from_webview"](input_data, user)
        )
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_name"], "AVIN")
        self.assertEqual(saved["store_vat"], AVIN_VAT)

    def test_redacted_epsilon_receipt_sample_saves_as_avin(self):
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            apply_personal_store_mapping=AsyncMock(),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        input_data = SimpleNamespace(
            raw_text=(
                "KONKAT A.T.E.\n"
                "Α.Φ.Μ.: 094057041\n"
                "Απόδειξη Λιανικής Πώλησης\n"
                "Γραμμές Παραστατικού"
            ),
            items=[{"description": "Καύσιμα", "quantity": 1, "total": 12.0}],
            store_name="",
            store_vat="",
            url="https://epsilondigital-3rd.epsilonnet.gr/DocViewer/sample-receipt",
            found_final_total=12.0,
            device_id="test-device",
        )
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(self.ns["import_receipt_from_webview"](input_data, user))
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_vat"], AVIN_VAT)
        self.assertEqual(saved["store_name"], "AVIN")

    def _mock_pdf_reader(self, text):
        self.ns["PdfReader"] = lambda _stream: SimpleNamespace(
            pages=[SimpleNamespace(extract_text=lambda: text)],
            is_encrypted=False,
        )

    def test_epsilon_pdf_extracts_avin_vat_total_and_product_rows(self):
        self._mock_pdf_reader(
            "AVIN OIL Α.Ε.\n"
            "Α.Φ.Μ.: 094057041\n"
            "Αρ. Παραστατικού: 12345\n"
            "Ημ/νία έκδοσης: 01/12/2026\n"
            "Περιγραφή Ποσότητα Τιμή Αξία\n"
            "Αμόλυβδη 95 1,000 1,850 1,85\n"
            "ΤΕΛΙΚΗ ΑΞΙΑ 1,85"
        )

        receipt = self.ns["parse_epsilon_pdf_receipt"](
            b"%PDF-fixture",
            "https://epsilondigital-3rd.epsilonnet.gr/DocViewer/receipt-123",
        )

        self.assertEqual(receipt["store_vat"], AVIN_VAT)
        self.assertEqual(receipt["store_name"], "AVIN")
        self.assertEqual(receipt["total"], 1.85)
        self.assertEqual(receipt["source_url"], "https://epsilondigital-3rd.epsilonnet.gr/DocViewer/receipt-123")
        self.assertEqual(len(receipt["items"]), 1)
        self.assertEqual(receipt["items"][0]["description"], "Αμόλυβδη 95")
        self.assertEqual(receipt["items"][0]["quantity"], 1.0)
        self.assertEqual(receipt["items"][0]["total_value"], 1.85)

    def test_epsilon_pdf_import_saves_receipt_with_original_source_link(self):
        self._mock_pdf_reader(
            "AVIN OIL Α.Ε.\n"
            "ΑΦΜ: 094057041\n"
            "Περιγραφή Ποσότητα Τιμή Αξία\n"
            "Αμόλυβδη 95 1,000 1,850 1,85\n"
            "ΤΕΛΙΚΗ ΑΞΙΑ 1,85"
        )
        receipts = fake_receipt_store()
        self.ns.update(
            db=SimpleNamespace(receipts=receipts),
            apply_personal_store_mapping=AsyncMock(),
            index_products_with_categories=AsyncMock(return_value=[]),
            ReceiptData=_SavedReceipt,
        )
        source_url = "https://epsilondigital-3rd.epsilonnet.gr/DocViewer/original"
        input_data = SimpleNamespace(
            device_id="test-device",
            url=source_url,
            pdf_base64=base64.b64encode(b"%PDF-fixture").decode("ascii"),
        )
        user = {"_id": "test-user", "email": "test@example.invalid"}

        result = asyncio.run(self.ns["import_receipt_from_epsilon_pdf"](input_data, user))
        saved = receipts.insert_one.await_args.args[0]

        self.assertEqual(result["status"], "success")
        self.assertEqual(saved["store_vat"], AVIN_VAT)
        self.assertEqual(saved["store_name"], "AVIN")
        self.assertEqual(saved["source_url"], source_url)
        self.assertEqual(saved["total"], 1.85)

    def test_epsilon_pdf_without_readable_text_offers_explicit_failure(self):
        self._mock_pdf_reader("")
        with self.assertRaises(ValueError) as context:
            self.ns["parse_epsilon_pdf_receipt"](b"%PDF-fixture", "https://epsilon.example/receipt")
        self.assertIn("manually", str(context.exception))

    def test_peppol_xml_resolves_avin_from_supplier_vat(self):
        xml = f"""<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
          xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
          xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
          <cbc:ID>{AVIN_VAT}|2026-12-01|A|1|1|1</cbc:ID>
          <cac:AccountingSupplierParty><cac:Party>
            <cbc:Name>AVIN OIL Α.Ε.</cbc:Name>
            <cac:PartyTaxScheme><cbc:CompanyID>EL{AVIN_VAT}</cbc:CompanyID></cac:PartyTaxScheme>
          </cac:Party></cac:AccountingSupplierParty>
        </Invoice>"""
        receipt = self.ns["parse_peppol_xml"](xml, "https://example.invalid/invoice")
        self.assertEqual(receipt["store_vat"], AVIN_VAT)
        self.assertEqual(receipt["store_name"], "AVIN")


if __name__ == "__main__":
    unittest.main()
