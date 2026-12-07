"""Fast offline ASGI tests for the stateless CA review boundary."""
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import httpx2 as httpx
from src.api.main import app, trial_balance_json
from src.ai.balance_sheet import HeadSuggestion
from test_balance_sheet import load_fixture


class GUIContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        tb, _ = load_fixture("company")
        self.tb = tb
        self.body = trial_balance_json.dump_python(tb, mode="json")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_offline_assets(self):
        for path, content in (("/", "CA review"), ("/static/app.js", "/compile"), ("/static/style.css", ":root")):
            r = await self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertIn(content, r.text)

    async def test_detection_schema_and_exact_confidence(self):
        r = await self.client.post("/detect-entity", json={"trial_balance":self.body, "entity_type":"llp"})
        self.assertEqual(r.status_code, 200)
        result = r.json()
        self.assertEqual(result["confidence"], "1")
        self.assertIn("Contribution", result["schemas"]["llp"]["heads"])
        self.assertIn("Trading", result["schemas"]["llp"]["sub_heads"])

    async def test_ambiguous_and_request_local_override(self):
        tb = replace(self.tb, header=replace(self.tb.header, entity_name="Unspecified"),
                     lines=tuple(replace(l, account_name="Ledger " + str(i)) for i,l in enumerate(self.tb.lines)))
        body = {"trial_balance":trial_balance_json.dump_python(tb, mode="json")}
        r = await self.client.post("/detect-entity", json=body)
        self.assertTrue(r.json()["ambiguous"])
        await self.client.post("/detect-entity", json={**body,"entity_type":"npo"})
        self.assertTrue((await self.client.post("/detect-entity",json=body)).json()["ambiguous"])

    async def test_numeric_money_rejected(self):
        self.body["lines"][0]["current_year_debit"] = 1.1
        r = await self.client.post("/detect-entity",json={"trial_balance":self.body})
        self.assertEqual(r.status_code,422)

    async def test_suggestions_wrap_f6_without_live_calls(self):
        row = HeadSuggestion("Sales","Revenue",Decimal("0.79"),"Review evidence","Trading")
        with patch("src.ai.balance_sheet.suggest_head_mappings",return_value=(row,)) as mock:
            r = await self.client.post("/suggest-mappings",json={
                "ledger_context":{"Sales":"credit"}, "entity_type":"llp",
                "user_id":"reviewer","source_doc_id":"source"})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json()["suggestions"][0]["confidence"],"0.79")
        self.assertEqual(r.json()["suggestions"][0]["sub_head"],"Trading")
        self.assertTrue(r.json()["suggestions"][0]["requires_review"])
        mock.assert_called_once()

    async def test_invalid_suggestion_returns_validation_error(self):
        with patch("src.ai.balance_sheet.suggest_head_mappings",side_effect=ValueError("invalid mapping")):
            r = await self.client.post("/suggest-mappings",json={
                "ledger_context":{"Sales":""},"entity_type":"llp","user_id":"ca","source_doc_id":"source"})
        self.assertEqual(r.status_code,422)
