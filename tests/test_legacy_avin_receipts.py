"""Tests for narrowly correcting previously misidentified AVIN receipts."""
import ast
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock


SERVER = Path(__file__).resolve().parents[1] / "server.py"


def load_update_function():
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "update_legacy_avin_receipts"
    ]
    if len(functions) != 1:
        raise AssertionError("Could not find the AVIN legacy-receipt update function.")

    namespace = {
        "db": SimpleNamespace(
            receipts=SimpleNamespace(update_many=AsyncMock(
                return_value=SimpleNamespace(modified_count=2)
            )),
            products=SimpleNamespace(update_many=AsyncMock(
                return_value=SimpleNamespace(modified_count=3)
            )),
        ),
        "logger": logging.getLogger(__name__),
    }
    exec(
        compile(ast.Module(body=functions, type_ignores=[]), str(SERVER), "exec"),
        namespace,
    )
    return namespace


class LegacyAvinReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_updates_only_unknown_receipts_with_avin_vat_and_only_the_name(self):
        namespace = load_update_function()

        changed_count = await namespace["update_legacy_avin_receipts"]()

        self.assertEqual(changed_count, 2)
        update_many = namespace["db"].receipts.update_many
        update_many.assert_awaited_once_with(
            {
                "store_vat": "094057041",
                "store_name": "Άγνωστο Κατάστημα",
            },
            {"$set": {"store_name": "AVIN"}},
        )

    async def test_reconciles_only_store_identity_on_avin_price_records(self):
        namespace = load_update_function()

        await namespace["update_legacy_avin_receipts"]()

        namespace["db"].products.update_many.assert_awaited_once_with(
            {
                "store_vat": "094057041",
                "store_name": "Άγνωστο Κατάστημα",
            },
            {"$set": {"store_name": "AVIN"}},
        )
