"""Regression tests for My Market name-based receipt recognition."""
import ast
from pathlib import Path
import unittest


SERVER = Path(__file__).resolve().parents[1] / "server.py"


def load_recognition_functions():
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    selected = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name)
                and target.id == "STORE_BRAND_KEYWORDS"
                for target in node.targets
            ):
                selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in {
            "detect_store_brand",
            "is_recognized_mymarket_name",
        }:
            selected.append(node)

    namespace = {}
    module = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))
    exec(compile(module, str(SERVER), "exec"), namespace)
    return namespace


class MyMarketRecognitionTests(unittest.TestCase):
    def test_known_my_market_issuer_names_are_recognized(self):
        is_recognized = load_recognition_functions()["is_recognized_mymarket_name"]
        self.assertTrue(is_recognized("MYMARKET ΑΝΩΝΥΜΗ ΕΤΑΙΡΕΙΑ"))
        self.assertTrue(is_recognized("MY MARKET"))
        self.assertFalse(is_recognized("UNKNOWN RETAILER"))

    def test_import_route_uses_the_name_fallback_before_prompting(self):
        source = SERVER.read_text(encoding="utf-8")
        self.assertIn(
            "if not store_recognized and is_recognized_mymarket_name(",
            source,
        )


if __name__ == "__main__":
    unittest.main()
