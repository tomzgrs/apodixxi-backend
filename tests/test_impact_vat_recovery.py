"""Focused Impact VAT regression tests with no application startup or DB."""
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


class FakeImpactSoup:
    def __init__(self, issuer_vat=""):
        self.issuer_vat = issuer_vat

    def find_all(self, *_args, **_kwargs):
        return []

    def find(self, *_args, **_kwargs):
        return None

    def select_one(self, selector):
        if selector == "#invoiceHeader .company-info .field-Vat .value" and self.issuer_vat:
            return FakeValue(self.issuer_vat)
        return None


def load_impact_definitions(issuer_vat=""):
    names = {"extract_impact_vat_from_url", "parse_impact", "approve_store_review"}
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
        "BeautifulSoup": lambda _html, _parser: FakeImpactSoup(issuer_vat),
        "parse_greek_number": lambda value: float(value or 0),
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

    def test_admin_can_approve_older_impact_request_with_missing_vat(self):
        namespace = load_impact_definitions()
        review_requests = SimpleNamespace(
            find_one=AsyncMock(return_value={
                "id": "review-id",
                "vat": "",
                "store_name": "TEST STORE",
                "receipt_url": IMPACT_URL,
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
            {"vat": "094532890"},
        )
        self.assertEqual(
            review_requests.update_one.await_args_list[0].args[1]["$set"]["vat"],
            "094532890",
        )


if __name__ == "__main__":
    unittest.main()
