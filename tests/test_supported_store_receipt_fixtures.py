"""Regression checks for anonymized receipt layouts from supported providers."""
import ast
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server.py"
FIXTURES = Path(__file__).parent / "fixtures" / "store_receipts"


class _Tag:
    def __init__(self, text):
        self.text = text

    def get_text(self, *args, **kwargs):
        return self.text


class _EntersoftSoup:
    """Minimal provider DOM stub for the fields used by parse_entersoft."""
    def __init__(self, html):
        self.html = html

    def find(self, name=None, **kwargs):
        if "BoldBlueHeader" in kwargs.get("class_", ""):
            match = re.search(
                r'<div class="BoldBlueHeader fontSize12pt">(.*?)</div>',
                self.html,
                re.DOTALL,
            )
            return _Tag(match.group(1).strip()) if match else None
        return None

    def find_all(self, *args, **kwargs):
        return []

    def get_text(self, *args, **kwargs):
        return re.sub(r"<[^>]+>", " ", self.html)


def load_definitions():
    function_names = {
        "get_store_name_from_vat",
        "detect_store_brand",
        "get_clean_store_name",
        "find_known_store_vats",
        "find_known_store_vat",
        "find_afm_in_text",
        "resolve_store_vat",
        "parse_greek_number",
        "parse_mydata_xml",
        "parse_peppol_xml",
        "parse_entersoft",
        "parse_webview_extracted",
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
            }:
                constants[target.id] = ast.literal_eval(node.value)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in function_names:
            node.decorator_list = []
            selected.append(node)

    if {node.name for node in selected} != function_names:
        raise AssertionError("Receipt fixture harness needs updating after server definitions change.")

    namespace = {
        "re": re,
        "ET": ET,
        "BeautifulSoup": lambda html, _parser: _EntersoftSoup(html),
        "logger": SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
        ),
        "_entersoft_clean_text": lambda html: html,
        "_parse_entersoft_items_from_text": lambda _text: [],
        "_parse_mart_pdf_preview": lambda _text, _url: None,
        **constants,
    }
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), str(SERVER), "exec"),
        namespace,
    )
    return namespace


class SupportedStoreReceiptFixtureTests(unittest.TestCase):
    def setUp(self):
        self.ns = load_definitions()

    def test_mydata_xml_fixture_resolves_sklavenitis(self):
        receipt = self.ns["parse_mydata_xml"](
            (FIXTURES / "mydata_sklavenitis.xml").read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["store_vat"], "800764388")
        self.assertEqual(receipt["store_name"], "ΣΚΛΑΒΕΝΙΤΗΣ")

    def test_peppol_supplier_tax_scheme_resolves_bazaar(self):
        receipt = self.ns["parse_peppol_xml"](
            (FIXTURES / "peppol_bazaar.xml").read_text(encoding="utf-8"),
            "https://example.invalid/redacted-invoice",
        )
        self.assertEqual(receipt["store_vat"], "094384144")
        self.assertEqual(receipt["store_name"], "BAZAAR")

    def test_entersoft_issuer_layout_resolves_kritikos(self):
        receipt = self.ns["parse_entersoft"](
            (FIXTURES / "entersoft_kritikos.html").read_text(encoding="utf-8"),
            "https://example.invalid/redacted-receipt",
        )
        self.assertEqual(receipt["store_vat"], "094247924")
        self.assertEqual(receipt["store_name"], "ΚΡΗΤΙΚΟΣ")

    def test_epsilon_webview_fixture_resolves_market_in(self):
        receipt = self.ns["parse_webview_extracted"](
            raw_text=(FIXTURES / "webview_market_in.txt").read_text(encoding="utf-8"),
            items_from_dom=[],
            store_hint="",
            source_url="https://epsilondigital-3rd.epsilonnet.gr/DocViewer/redacted",
            found_final_total=2.40,
        )
        self.assertEqual(receipt["store_vat"], "800469072")
        self.assertEqual(receipt["store_name"], "MARKET IN")

    def test_unknown_vat_stays_unmapped_instead_of_guessing_from_provider(self):
        receipt = self.ns["parse_webview_extracted"](
            raw_text="NEIGHBORHOOD GROCERY LTD\nΑ.Φ.Μ.: 123456789",
            items_from_dom=[],
            store_hint="",
            source_url="https://epsilondigital-3rd.epsilonnet.gr/DocViewer/redacted",
        )
        self.assertEqual(receipt["store_vat"], "123456789")
        # The provider URL is shared, so the parser must not infer a supported
        # chain from it when only an unmapped VAT and legal issuer text remain.
        self.assertEqual(receipt["store_name"], "Άγνωστο Κατάστημα")

    def test_ambiguous_known_vats_are_recorded_without_selecting_a_store(self):
        case = json.loads((FIXTURES / "ambiguous_vats.json").read_text(encoding="utf-8"))
        candidates = self.ns["find_known_store_vats"](case["raw_text"])
        self.assertEqual(candidates, case["candidate_vats"])
        self.assertEqual(
            self.ns["resolve_store_vat"](case["raw_text"], case["current_vat"]),
            case["expected_store_vat"],
        )
        receipt = self.ns["parse_webview_extracted"](
            raw_text=case["raw_text"],
            items_from_dom=[],
            store_hint="",
            source_url="https://epsilondigital-3rd.epsilonnet.gr/DocViewer/redacted",
        )
        self.assertEqual(receipt["store_vat"], case["expected_store_vat"])
        self.assertEqual(receipt["store_name"], case["expected_store_name"])

    def test_webview_vat_map_matches_all_server_supported_vats(self):
        server_tree = ast.parse(SERVER.read_text(encoding="utf-8"))
        server_mapping = next(
            ast.literal_eval(node.value)
            for node in server_tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "STORE_VAT_MAPPING"
                for target in node.targets
            )
        )
        webview_source = (
            ROOT / "frontend" / "app" / "webview-import.tsx"
        ).read_text(encoding="utf-8")
        match = re.search(r"var VAT_STORE_MAP=\{([^}]+)\}", webview_source)
        self.assertIsNotNone(match)
        webview_mapping = dict(re.findall(r"'(\d{9})':'([^']+)'", match.group(1)))
        self.assertEqual(webview_mapping, server_mapping)


if __name__ == "__main__":
    unittest.main()
