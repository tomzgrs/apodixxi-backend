"""Focused Impact and S1 eInvoice regression tests without app startup or DB."""
import ast
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlparse


SERVER = Path(__file__).resolve().parents[1] / "server.py"
IMPACT_URL = (
    "https://einvoice.impact.gr/p/EL094532890/"
    "receipt-token/signature-token"
)
S1_URL = (
    "https://einvoice-portal.s1ecos.gr/v/EL998432419-924700264-"
    "F4982BBC793A09B4396F6596DB5155EB6A7F8FAF-C73E12F9C222418FAD455E0FC0E0D943"
)
S1_CANONICAL_URL = (
    "https://einvoice.s1ecos.gr/p/EL998432419/"
    "AA8F7F8524D9D0F50AB7E57471A408671C5E8532/C73E12F9C222418FAD455E0FC0E0D943"
)


class ImportErrorResponse(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class FakeValue:
    def __init__(self, value):
        self.value = value

    def get_text(self, strip=False):
        return self.value.strip() if strip else self.value


class FakeCell:
    def __init__(self, header, value):
        self.header = header
        self.value = value

    def get(self, key, default=None):
        return self.header if key == "data-header" else default

    def find(self, *_args, **_kwargs):
        return FakeValue(self.value)

    def get_text(self, strip=False):
        return self.value.strip() if strip else self.value


class FakeRow:
    def __init__(self, cells):
        self.cells = [FakeCell(*cell) for cell in cells]

    def find_all(self, name):
        return self.cells if name == "td" else []


class FakeTbody:
    def __init__(self, rows):
        self.rows = [FakeRow(row) for row in rows]

    def find_all(self, name):
        return self.rows if name == "tr" else []


class FakeTable:
    def __init__(self, rows):
        self.tbody = FakeTbody(rows)

    def find(self, name):
        return self.tbody if name == "tbody" else None


class FakeImpactSoup:
    def __init__(self, issuer_vat="", rows=None):
        self.issuer_vat = issuer_vat
        self.rows = rows or []

    def find_all(self, *_args, **_kwargs):
        return []

    def find(self, name, **_kwargs):
        return FakeTable(self.rows) if name == "table" and self.rows else None

    def select_one(self, selector):
        if selector == "#invoiceHeader .company-info .field-Vat .value" and self.issuer_vat:
            return FakeValue(self.issuer_vat)
        summaries = {
            ".field-TotalNetAmount .value": "7,90",
            ".field-TotalVATAmount .value": "1,90",
            ".field-TotalGrossValue .value": "9,80",
        }
        if selector in summaries:
            return FakeValue(summaries[selector])
        return None

    def get_text(self, **_kwargs):
        return ""


S1_ROWS = [
    [
        ("Κωδικός", "2521470009"), ("Περιγραφή", "ADMIRAL ΣΚΟΥΦΟΣ OMAK JR"),
        ("Ποσότητα", "1,00"), ("M.M.", "ΤΕΜ"), ("Τιμή Μονάδας", "7,95"),
        ("Εκπτ. 1 %", "68,55"), ("Καθαρή Αξία", "2,02"),
        ("Κατηγορία Φ.Π.Α", "24"), ("Σύνολο Φ.Π.Α", "0,85"), ("Τελικό", "2,50"),
    ],
    [
        ("Κωδικός", "3821430017"), ("Περιγραφή", "ADMIRAL ΚΑΣΚΟΛ NER"),
        ("Ποσότητα", "1,00"), ("M.M.", "ΤΕΜ"), ("Τιμή Μονάδας", "9,99"),
        ("Εκπτ. 1 %", "70,00"), ("Καθαρή Αξία", "2,41"),
        ("Κατηγορία Φ.Π.Α", "24"), ("Σύνολο Φ.Π.Α", "1,04"), ("Τελικό", "3,00"),
    ],
    [
        ("Κωδικός", "2521430025"), ("Περιγραφή", "ADMIRAL ΣΚΟΥΦΟΣ NIKI"),
        ("Ποσότητα", "1,00"), ("M.M.", "ΤΕΜ"), ("Τιμή Μονάδας", "5,99"),
        ("Εκπτ. 1 %", "70,00"), ("Καθαρή Αξία", "1,45"),
        ("Κατηγορία Φ.Π.Α", "24"), ("Σύνολο Φ.Π.Α", "0,63"), ("Τελικό", "1,80"),
    ],
    [
        ("Κωδικός", "3821410007"), ("Περιγραφή", "ADMIRAL ΚΑΣΚΟΛ LADI"),
        ("Ποσότητα", "1,00"), ("M.M.", "ΤΕΜ"), ("Τιμή Μονάδας", "7,90"),
        ("Εκπτ. 1 %", "68,35"), ("Καθαρή Αξία", "2,02"),
        ("Κατηγορία Φ.Π.Α", "24"), ("Σύνολο Φ.Π.Α", "0,85"), ("Τελικό", "2,50"),
    ],
]


def load_impact_definitions(issuer_vat="", rows=None):
    names = {
        "extract_impact_vat_from_url", "extract_s1ecos_vat_from_url",
        "parse_impact", "detect_provider", "approve_store_review",
    }
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    selected = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in names:
            continue
        node.decorator_list = []
        if node.name == "approve_store_review":
            node.args.defaults = [ast.Constant(None), ast.Constant(None)]
        selected.append(node)

    namespace = {
        "re": re,
        "urlparse": urlparse,
        "datetime": datetime,
        "timezone": timezone,
        "HTTPException": ImportErrorResponse,
        "BeautifulSoup": lambda _html, _parser: FakeImpactSoup(issuer_vat, rows),
        "parse_greek_number": lambda value: float(str(value or 0).replace(",", ".")),
        "resolve_store_vat": lambda _text, current: current,
        "get_clean_store_name": lambda _vat, name: name,
    }
    module = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))
    exec(compile(module, str(SERVER), "exec"), namespace)
    return namespace


class ImpactVatRecoveryTests(unittest.TestCase):
    def test_reads_issuer_vat_from_current_impact_markup(self):
        namespace = load_impact_definitions("EL094532890")
        receipt = namespace["parse_impact"]("<html></html>", IMPACT_URL)
        self.assertEqual(receipt["store_vat"], "094532890")

    def test_falls_back_to_vat_encoded_in_impact_receipt_url(self):
        namespace = load_impact_definitions()
        receipt = namespace["parse_impact"]("<html></html>", IMPACT_URL)
        self.assertEqual(receipt["store_vat"], "094532890")

    def test_url_fallback_requires_the_impact_host_and_url_shape(self):
        extract = load_impact_definitions()["extract_impact_vat_from_url"]
        self.assertEqual(extract(IMPACT_URL), "094532890")
        self.assertEqual(
            extract(IMPACT_URL.replace("einvoice.impact.gr", "evil.example")),
            "",
        )
        self.assertEqual(
            extract("https://einvoice.impact.gr/p/EL123/one/two"),
            "",
        )

    def test_s1_portal_and_canonical_urls_use_the_impact_layout_parser(self):
        namespace = load_impact_definitions()
        self.assertEqual(namespace["detect_provider"](S1_URL), "impact")
        self.assertEqual(namespace["detect_provider"](S1_CANONICAL_URL), "impact")
        self.assertEqual(namespace["extract_s1ecos_vat_from_url"](S1_URL), "998432419")
        self.assertEqual(
            namespace["extract_s1ecos_vat_from_url"](S1_CANONICAL_URL),
            "998432419",
        )
        self.assertEqual(
            namespace["extract_s1ecos_vat_from_url"](
                S1_URL.replace("einvoice-portal.s1ecos.gr", "evil.example")
            ),
            "",
        )

    def test_s1_receipt_items_and_totals_are_parsed_without_treating_percent_as_euros(self):
        namespace = load_impact_definitions(rows=S1_ROWS)
        receipt = namespace["parse_impact"]("<html></html>", S1_URL)

        self.assertEqual(receipt["store_vat"], "998432419")
        self.assertEqual(receipt["provider"], "S1 eInvoice")
        self.assertEqual(len(receipt["items"]), 4)
        self.assertEqual(receipt["items"][0]["vat_percent"], 24)
        self.assertEqual(receipt["items"][0]["discount"], 4.39)
        self.assertEqual(receipt["total"], 9.8)
        self.assertEqual(receipt["net_total"], 7.9)
        self.assertEqual(receipt["vat_total"], 1.9)
        self.assertEqual(receipt["subtotal"], 31.83)
        self.assertEqual(receipt["discount_total"], 22.03)

    def test_admin_can_approve_older_s1_request_with_missing_vat(self):
        namespace = load_impact_definitions()
        review_requests = SimpleNamespace(
            find_one=AsyncMock(return_value={
                "id": "review-id",
                "vat": "",
                "store_name": "TEST STORE",
                "receipt_url": S1_URL,
            }),
            update_one=AsyncMock(),
        )
        approved_stores = SimpleNamespace(update_one=AsyncMock())
        namespace.update(
            ADMIN_PASSWORD="test-admin-key",
            db=SimpleNamespace(
                store_review_requests=review_requests,
                approved_stores=approved_stores,
            ),
            refresh_approved_stores=AsyncMock(),
        )

        result = asyncio.run(namespace["approve_store_review"](
            "review-id", admin_key="test-admin-key"
        ))

        self.assertTrue(result["success"])
        self.assertEqual(
            approved_stores.update_one.await_args.args[0],
            {"vat": "998432419"},
        )
        self.assertEqual(
            review_requests.update_one.await_args_list[0].args[1]["$set"]["vat"],
            "998432419",
        )


if __name__ == "__main__":
    unittest.main()
