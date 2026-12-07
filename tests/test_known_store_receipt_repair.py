"""Tests for the admin preview-and-correct flow for old unknown-store receipts."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


SERVER = Path(__file__).resolve().parents[1] / "server.py"


class ResponseError(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        super().__init__(detail)


def load_repair_functions():
    names = {
        "unknown_store_receipt_query",
        "get_repair_store_name",
        "get_known_store_repair_options",
        "preview_known_store_receipt_repair",
        "apply_known_store_receipt_repair",
    }
    functions = [
        node for node in ast.parse(SERVER.read_text(encoding="utf-8")).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    if len(functions) != len(names):
        raise AssertionError("Could not find all known-store repair functions.")
    for function in functions:
        function.decorator_list = []
        function.args.defaults = [ast.Constant(None) for _ in function.args.defaults]

    cursor = SimpleNamespace(
        sort=Mock(),
        limit=Mock(),
        to_list=AsyncMock(return_value=[
            {"id": "receipt-1", "date": "2026-12-01", "total": 12.5, "items": [{}, {}]},
        ]),
    )
    cursor.sort.return_value = cursor
    cursor.limit.return_value = cursor
    db = SimpleNamespace(
        receipts=SimpleNamespace(
            count_documents=AsyncMock(return_value=1),
            find=Mock(return_value=cursor),
            update_many=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
        ),
        approved_stores=SimpleNamespace(
            find=Mock(return_value=SimpleNamespace(to_list=AsyncMock(return_value=[]))),
        ),
    )
    env = {
        "re": __import__("re"),
        "db": db,
        "STORE_VAT_MAPPING": {"094057041": "AVIN"},
        "APPROVED_VAT_MAPPING": {},
        "ADMIN_PASSWORD": "admin-secret",
        "verify_admin_token": AsyncMock(return_value=True),
        "find_approved_store": AsyncMock(return_value=None),
        "HTTPException": ResponseError,
    }
    exec(
        compile(ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[])), str(SERVER), "exec"),
        env,
    )
    return env


class KnownStoreReceiptRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_counts_only_unknown_receipts_with_the_exact_vat(self):
        env = load_repair_functions()

        result = await env["preview_known_store_receipt_repair"](
            "094057041", None, "valid-admin-token"
        )

        query = {
            "store_vat": "094057041",
            "$or": [
                {"store_name": "Άγνωστο Κατάστημα"},
                {"store_name": ""},
                {"store_name": None},
            ],
        }
        env["db"].receipts.count_documents.assert_awaited_once_with(query)
        self.assertEqual(result["store_name"], "AVIN")
        self.assertEqual(result["matching_count"], 1)
        self.assertEqual(result["sample_receipts"][0], {
            "id": "receipt-1",
            "date": "2026-12-01",
            "total": 12.5,
            "product_count": 2,
        })

    async def test_preview_rejects_unmapped_vat_without_searching_receipts(self):
        env = load_repair_functions()

        with self.assertRaises(ResponseError) as error:
            await env["preview_known_store_receipt_repair"](
                "012345678", None, "valid-admin-token"
            )

        self.assertEqual(error.exception.status_code, 400)
        env["db"].receipts.count_documents.assert_not_awaited()

    async def test_apply_changes_only_unknown_receipt_store_name_for_exact_vat(self):
        env = load_repair_functions()

        result = await env["apply_known_store_receipt_repair"](
            "094057041", None, "valid-admin-token"
        )

        env["db"].receipts.update_many.assert_awaited_once_with(
            env["unknown_store_receipt_query"]("094057041"),
            {"$set": {"store_name": "AVIN"}},
        )
        self.assertEqual(result["modified_count"], 1)

    async def test_unauthorized_apply_does_not_update_receipts(self):
        env = load_repair_functions()

        with self.assertRaises(ResponseError) as error:
            await env["apply_known_store_receipt_repair"]("094057041", None, None)

        self.assertEqual(error.exception.status_code, 403)
        env["db"].receipts.update_many.assert_not_awaited()

    async def test_approved_named_store_is_a_trusted_mapping(self):
        env = load_repair_functions()
        env["find_approved_store"].return_value = "Neighborhood Market"

        result = await env["get_repair_store_name"]("012345678")

        self.assertEqual(result, "Neighborhood Market")
        env["find_approved_store"].assert_awaited_once_with("012345678")

    async def test_options_are_admin_only_and_exclude_unnamed_approved_stores(self):
        env = load_repair_functions()

        with self.assertRaises(ResponseError) as error:
            await env["get_known_store_repair_options"](None, None)
        self.assertEqual(error.exception.status_code, 403)

        approved_cursor = SimpleNamespace(to_list=AsyncMock(return_value=[
            {"vat": "EL012345678", "store_name": "Neighborhood Market"},
            {"vat": "987654321", "store_name": ""},
        ]))
        env["db"].approved_stores.find.return_value = approved_cursor
        result = await env["get_known_store_repair_options"](None, "valid-admin-token")

        self.assertEqual(result["stores"], [
            {"vat": "094057041", "store_name": "AVIN"},
            {"vat": "012345678", "store_name": "Neighborhood Market"},
        ])


if __name__ == "__main__":
    unittest.main()
