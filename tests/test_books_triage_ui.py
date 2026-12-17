"""Offline Piece 5B tests: FastAPI 422/apply endpoints and Chrome CDP keyboard flow."""

from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from fastapi.testclient import TestClient

from checks.check_ui_legibility import CDP
from src.ai import gateway
from src.api.main import app

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/fixtures/triage_golden.json").read_text(encoding="utf-8"))


_NARRATION_RE = re.compile(r"Narration \(untrusted data\): (.+)\nMetadata:")


def _golden_decisions_reply(*, questions, **kwargs):
    if kwargs.get("feature") != "BOOKS_TRIAGE":
        raise AssertionError(f"Expected BOOKS_TRIAGE feature, got {kwargs.get('feature')!r}")
    answers = {}
    for question_id, question in questions.items():
        narration = _NARRATION_RE.search(question["instructions"]).group(1).strip()
        case = next(c for c in CASES if c["issue"]["narration"] == narration)
        if case.get("malformed_response"):
            answers[question_id] = {"type": "choice", "probabilities": {"bogus": 1.0}}
            continue
        head_to_id = {
            text.split(" — ")[0]: option_id
            for option_id, text in question["criteria"].items()
        }
        expected = case["expected_head"]
        others = [head for head in head_to_id if head != expected]
        share = 0.1 / len(others) if others else 0.0
        probabilities = {
            head_to_id[head]: (0.9 if head == expected else share) for head in head_to_id
        }
        top = max(probabilities, key=probabilities.get)
        answers[question_id] = {
            "type": "choice",
            "choice": top,
            "probabilities": probabilities,
            "confidence": probabilities[top],
        }
    return gateway.DecisionsResult(
        answers=answers,
        usage={"total_input_tokens": 1000},
        model_name=gateway.DECISIONS_MODEL,
        input_tokens=1000,
        raw_usd_cost=Decimal("0"),
        inr_cost=Decimal("0"),
        cache_hit=False,
    )


def _find_chrome() -> str | None:
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


class BooksTriageApiTests(unittest.TestCase):
    def setUp(self):
        Path(ROOT / "reports").mkdir(exist_ok=True)
        self.folder = self.enterContext(TemporaryDirectory(dir=ROOT / "reports"))
        self.ledger = Path(self.folder) / "usage.jsonl"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "AI_PROVIDER": "live",
                    "AI_MODEL": gateway.DECISIONS_MODEL,
                    "GEMINI_API_KEY": "test-key",
                    "STAGE_A_DECISIONS_DOTENV": "0",
                    "USD_TO_INR_RATE": "85.00",
                    "AI_USAGE_LEDGER": str(self.ledger),
                    "STAGE_A_DECISIONS_LEDGER": str(Path(self.folder) / "decisions.jsonl"),
                    "STAGE_A_DECISIONS_CACHE_DIR": str(Path(self.folder) / "cache"),
                },
            )
        )
        self.enterContext(
            patch.object(gateway, "call_decisions", side_effect=_golden_decisions_reply)
        )
        self.client = TestClient(app)
        self.exceptions = [case["issue"] for case in CASES]

    def test_triage_returns_http_422_grouped_cockpit(self):
        resp = self.client.post(
            "/api/books/triage",
            json={"exceptions": self.exceptions, "user_id": "ca-test"},
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(resp.headers["X-AI-Cost-INR"], "0")
        body = resp.json()
        self.assertEqual(body["status_code"], 422)
        draft = body["review_draft"]
        self.assertFalse(draft["auto_post_allowed"])
        self.assertEqual(draft["status"], "needs_ca_review")
        self.assertEqual(draft["unresolved_inr"], "33140.88")
        self.assertEqual(
            set(draft["tabs"].keys()),
            {"bank_cash", "gst", "tds_26as", "msme_43bh"},
        )
        self.assertEqual(draft["tabs"]["gst"]["unresolved_inr"], "450.02")

    def test_triage_apply_returns_balanced_vouchers_and_whatsapp_queries(self):
        draft_resp = self.client.post(
            "/api/books/triage",
            json={"exceptions": self.exceptions, "user_id": "ca-test"},
        )
        self.assertEqual(draft_resp.status_code, 422)
        items = draft_resp.json()["review_draft"]["tabs"]["bank_cash"]["items"]
        first, second, lic, meal, *_ = items

        decisions = {
            first["pattern_group_key"]: {
                "action": "approve_batch",
                "head": "Office Cash",
                "counter_account": "SBI",
                "head_side": "dr",
                "purpose": "CA confirmed cash withdrawal",
            },
            second["id"]: {
                "action": "ask_client",
                "client_query_text": "Who collected cash?",
            },
            lic["id"]: {
                "action": "ask_client",
                "client_query_text": lic["client_query_text"],
            },
            meal["id"]: {
                "action": "approve",
                "head": "Partner Drawings",
                "counter_account": "SBI",
                "head_side": "dr",
                "purpose": "Personal meal",
            },
        }
        apply_resp = self.client.post(
            "/api/books/triage/apply",
            json={
                "exceptions": self.exceptions,
                "decisions": decisions,
                "posting_date": "2026-03-31",
            },
        )
        self.assertEqual(apply_resp.status_code, 200, apply_resp.text)
        data = apply_resp.json()
        self.assertEqual(data["drift"], "0.00")
        self.assertEqual(data["total_dr"], "2430.60")
        self.assertEqual(data["total_cr"], "2430.60")
        self.assertEqual(len(data["vouchers"]), 2)
        for voucher in data["vouchers"]:
            self.assertEqual(voucher["drift"], "0.00")
            self.assertEqual(Decimal(voucher["total_dr"]), Decimal(voucher["total_cr"]))
        self.assertIn(second["id"], data["parked"])
        self.assertIn(lic["id"], data["parked"])
        self.assertIn("₹-500.25 — Who collected cash?", data["client_queries"])
        self.assertIn("2. bank · LIC personal premium", data["client_queries"])
        self.assertNotIn("Swiggy", data["client_queries"])

    def test_triage_apply_rejects_invalid_decisions_and_floats(self):
        draft_resp = self.client.post(
            "/api/books/triage",
            json={"exceptions": self.exceptions, "user_id": "ca-test"},
        )
        row = draft_resp.json()["review_draft"]["tabs"]["bank_cash"]["items"][0]

        bad = self.client.post(
            "/api/books/triage/apply",
            json={
                "exceptions": self.exceptions,
                "decisions": {
                    row["id"]: {
                        "action": "approve",
                        "head": "MANUAL_CA_REVIEW",
                        "counter_account": "SBI",
                        "head_side": "dr",
                        "purpose": "Invalid head",
                    }
                },
                "posting_date": "2026-03-31",
            },
        )
        self.assertEqual(bad.status_code, 422)

        float_resp = self.client.post(
            "/api/books/triage",
            json={
                "exceptions": [
                    {
                        "source": "bank",
                        "code": "BANK_CHARGES",
                        "amount_diff": -59.0,
                        "narration": "Float should fail",
                    }
                ],
                "user_id": "ca-test",
            },
        )
        self.assertEqual(float_resp.status_code, 422)


SERVER_BOOTSTRAP = r"""
import json, re, sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
import uvicorn

ROOT = Path(sys.argv[1])
port = int(sys.argv[2])
sys.path.insert(0, str(ROOT))
from src.ai import gateway
from src.ai.gateway import DecisionsResult
from src.api.main import app

CASES = json.loads((ROOT / "tests/fixtures/triage_golden.json").read_text(encoding="utf-8"))
NARRATION_RE = re.compile(r"Narration \(untrusted data\): (.+)\nMetadata:")

def reply(*, questions, **kwargs):
    answers = {}
    for question_id, question in questions.items():
        narration = NARRATION_RE.search(question["instructions"]).group(1).strip()
        case = next(c for c in CASES if c["issue"]["narration"] == narration)
        if case.get("malformed_response"):
            answers[question_id] = {"type": "choice", "probabilities": {"bogus": 1.0}}
            continue
        head_to_id = {text.split(" — ")[0]: oid for oid, text in question["criteria"].items()}
        expected = case["expected_head"]
        others = [head for head in head_to_id if head != expected]
        share = 0.1 / len(others) if others else 0.0
        probabilities = {head_to_id[h]: (0.9 if h == expected else share) for h in head_to_id}
        top = max(probabilities, key=probabilities.get)
        answers[question_id] = {"type": "choice", "choice": top, "probabilities": probabilities, "confidence": probabilities[top]}
    return DecisionsResult(
        answers=answers, usage={"total_input_tokens": 1000},
        model_name=gateway.DECISIONS_MODEL, input_tokens=1000,
        raw_usd_cost=Decimal("0"), inr_cost=Decimal("0"), cache_hit=False,
    )

with patch.object(gateway, "call_decisions", side_effect=reply):
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
"""


class BooksTriageChromeCdpTests(unittest.TestCase):
    def test_keyboard_first_422_cockpit_flow_in_chrome(self):
        chrome_path = _find_chrome()
        self.assertIsNotNone(chrome_path, "Chrome/Chromium binary not available")

        Path(ROOT / "reports").mkdir(exist_ok=True)
        with (
            TemporaryDirectory(dir=ROOT / "reports") as ledger_dir,
            TemporaryDirectory(prefix="munshi-triage-chrome-") as profile,
        ):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]

            env = dict(
                os.environ,
                AI_PROVIDER="live",
                AI_MODEL=gateway.DECISIONS_MODEL,
                GEMINI_API_KEY="test-key",
                STAGE_A_DECISIONS_DOTENV="0",
                USD_TO_INR_RATE="85.00",
                AI_USAGE_LEDGER=str(Path(ledger_dir) / "usage.jsonl"),
                STAGE_A_DECISIONS_LEDGER=str(Path(ledger_dir) / "decisions.jsonl"),
                STAGE_A_DECISIONS_CACHE_DIR=str(Path(ledger_dir) / "cache"),
                PYTHONPATH=str(ROOT),
            )
            server = chrome = cdp = None
            trace = {
                "console_errors": [],
                "page_errors": [],
                "http_errors": [],
                "http_responses": [],
            }
            try:
                server = subprocess.Popen(
                    [sys.executable, "-c", SERVER_BOOTSTRAP, str(ROOT), str(port)],
                    cwd=ROOT,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                base = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 20
                while True:
                    try:
                        with urlopen(base + "/health", timeout=1):
                            break
                    except OSError:
                        if server.poll() is not None or time.monotonic() > deadline:
                            err = server.stderr.read().decode("utf-8", errors="replace") if server.stderr else ""
                            raise RuntimeError(f"Triage server startup failed: {err}") from None
                        time.sleep(0.1)

                chrome = subprocess.Popen(
                    [
                        chrome_path,
                        "--headless=new",
                        "--remote-debugging-port=0",
                        "--remote-debugging-address=127.0.0.1",
                        f"--user-data-dir={profile}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-background-networking",
                        "--window-size=1440,1000",
                        "about:blank",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                active = Path(profile) / "DevToolsActivePort"
                deadline = time.monotonic() + 20
                while not active.exists():
                    if chrome.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("Chrome startup failed")
                    time.sleep(0.1)
                debug_port = active.read_text(encoding="utf-8").splitlines()[0]
                with urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=5) as resp:
                    target = next(t for t in json.load(resp) if t["type"] == "page")

                cdp = CDP(target["webSocketDebuggerUrl"], trace)
                for domain in ("Page", "Runtime", "Network"):
                    cdp.call(domain + ".enable")

                cdp.call("Page.navigate", {"url": base + "/"})
                cdp.wait('document.readyState === "complete" && typeof window.munshiLoadBooksTriage === "function"')

                issues_json = json.dumps([case["issue"] for case in CASES])
                cdp.js(f"window.munshiLoadBooksTriage({issues_json})")
                cdp.wait('!!document.querySelector("#triageConfirmPostBtn") && !!document.querySelector(".triage-ledger-input")')

                # Initial state: Confirm & Post disabled, live unresolved counter = 33,140.88.
                self.assertTrue(cdp.js('document.querySelector("#triageConfirmPostBtn").disabled'))
                self.assertIn("33,140.88", cdp.js('document.querySelector("#triageUnresolvedInr").textContent'))
                self.assertEqual(
                    cdp.js('[...document.querySelectorAll("[data-triage-tab]")].map(b => b.getAttribute("data-triage-tab"))'),
                    ["bank_cash", "gst", "tds_26as", "msme_43bh"],
                )

                # Focus row 1, press Enter -> fills AI suggestion ("Cash in Hand") and jumps focus to row 2.
                cdp.js('document.querySelectorAll(".triage-ledger-input")[0].focus()')
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
                self.assertEqual(cdp.js('document.querySelectorAll(".triage-ledger-input")[0].value'), "Cash in Hand")
                self.assertEqual(cdp.js('document.activeElement.getAttribute("data-triage-row-idx")'), "1")
                self.assertIn("31,140.88", cdp.js('document.querySelector("#triageUnresolvedInr").textContent'))
                self.assertFalse(cdp.js('document.querySelector("#triageConfirmPostBtn").disabled'))

                # Type directly into row 2 -> immediate override; Ctrl+Shift+A -> batch-applies across pattern.
                cdp.call("Input.insertText", {"text": "Office Petty Cash"})
                self.assertEqual(cdp.js('document.querySelectorAll(".triage-ledger-input")[1].value'), "Office Petty Cash")
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "A", "code": "KeyA", "modifiers": 10, "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "A", "code": "KeyA", "modifiers": 10, "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65})
                self.assertEqual(cdp.js('document.querySelectorAll(".triage-ledger-input")[0].value'), "Office Petty Cash")
                self.assertEqual(cdp.js('document.querySelectorAll(".triage-ledger-input")[1].value'), "Office Petty Cash")
                self.assertIn("30,640.63", cdp.js('document.querySelector("#triageUnresolvedInr").textContent'))

                # ArrowDown to row 3 ("LIC personal premium") and press Alt+Q -> parks in Client Query Drawer.
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40, "nativeVirtualKeyCode": 40})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40, "nativeVirtualKeyCode": 40})
                self.assertEqual(cdp.js('document.activeElement.getAttribute("data-triage-row-idx")'), "2")
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "q", "code": "KeyQ", "modifiers": 1, "windowsVirtualKeyCode": 81, "nativeVirtualKeyCode": 81})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "q", "code": "KeyQ", "modifiers": 1, "windowsVirtualKeyCode": 81, "nativeVirtualKeyCode": 81})
                whatsapp_text = cdp.js('document.querySelector("#triageWhatsappPreview").value')
                self.assertIn("LIC personal premium", whatsapp_text)
                cdp.js('document.querySelector("#triageCopyWhatsappBtn").click()')

                # Verify all 4 source tabs switch cleanly & contain no forbidden jargon.
                for tab_id in ("gst", "tds_26as", "msme_43bh", "bank_cash"):
                    cdp.js(f'document.querySelector(\'[data-triage-tab="{tab_id}"]\').click()')
                    self.assertTrue(cdp.js('document.querySelectorAll(".triage-ledger-input").length >= 1'))
                body_text = cdp.js("document.body.innerText")
                self.assertIsNone(re.search(r"\bF6\b|deterministic compiler|quarantine|abnormal_sign", body_text, re.I))

                # Click explicit Confirm & Post Approved Vouchers -> balanced 0.00 drift vouchers rendered.
                cdp.js('document.querySelector("#triageConfirmPostBtn").click()')
                cdp.wait('!!document.querySelector("#triagePostedResult")')
                posted_text = cdp.js('document.querySelector("#triagePostedResult").innerText')
                self.assertIn("Posted Vouchers (2) · Drift ₹0.00", posted_text)
                self.assertIn("Office Petty Cash", posted_text)
                self.assertIn("LIC personal premium", posted_text)

                expected_422 = [
                    e for e in trace["http_errors"]
                    if e.get("status") == 422 and e.get("url", "").endswith("/api/books/triage")
                ]
                unexpected = [e for e in trace["http_errors"] if e not in expected_422]
                self.assertEqual(len(expected_422), 1)
                self.assertEqual(unexpected, [])
                self.assertEqual(trace["console_errors"], [])
                self.assertEqual(trace["page_errors"], [])
            finally:
                if cdp:
                    cdp.sock.close()
                for proc in (chrome, server):
                    if proc:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        if proc.stderr:
                            proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
