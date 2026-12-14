"""Door 2 against the real ASGI routes and a clean headless Chrome profile."""

from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from urllib.request import urlopen

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from checks.check_ui_legibility import CDP
from src.api.main import app
from src.books import load_snapshot
from src.books.cma.excel import FORMS

CLOSE = "/api/books/close-and-compile"
ROOT = Path(__file__).resolve().parents[1]


class BooksFlow(TestCase):
    def test_five_entities_require_complete_review(self):
        client = TestClient(app)
        for entity in ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo"):
            with self.subTest(entity=entity):
                payload = client.get("/api/books/sample/" + entity).json()
                draft = client.post(CLOSE, json=payload)
                self.assertEqual(draft.status_code, 422)
                tabs = draft.json()["review_draft"]["tabs"]
                bank, tax = (tabs[key]["items"][0] for key in ("bank_cash", "tds_26as"))
                payload["decisions"] = {bank["id"]: dict(
                    action="approve", head="Cash in Hand", head_side="dr",
                    counter_account="Bank Account", purpose="ATM withdrawal",
                )}
                self.assertEqual(client.post(CLOSE, json=payload).status_code, 422)
                payload["decisions"][tax["id"]] = {"action": "ask_client"}
                response = client.post(CLOSE, json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                self.assertEqual(data["entity_type"], entity)
                self.assertEqual(Decimal(data["statement"]["balance_difference"]["cy"]), 0)
                self.assertEqual(data["triage"]["parked"], [tax["id"]])
                self.assertEqual(len(data["triage"]["vouchers"]), 1)
                self.assertEqual(data["schedules"]["AS9"]["net"], "1200000.00")
                self.assertEqual(data["spread"]["years"][0]["ratios"]["dscr"], "4.80")
                payload["books"]["opening_balances"][0]["dr"] = "1500000.01"
                self.assertIn("UNBALANCED_OPENING", client.post(CLOSE, json=payload).text)

    def test_reject_numeric_amounts_and_ratios(self):
        client = TestClient(app)
        payload = client.get("/api/books/sample/llp").json()
        payload["books"]["opening_balances"][0]["dr"] = 1500000
        self.assertIn("decimal string", client.post(CLOSE, json=payload).text)
        payload["books"]["opening_balances"][0]["dr"] = "1500000"
        payload["partners"]["Partner 1"]["ratio_percent"] = 50
        self.assertIn("Decimal strings", client.post(CLOSE, json=payload).text)

    def launch(self, args, **kwargs):
        process = subprocess.Popen(args, **kwargs)
        self.addCleanup(process.wait, timeout=10)
        self.addCleanup(process.terminate)
        return process

    def wait_file(self, path):
        deadline = time.monotonic() + 15
        while not path.exists() or not path.stat().st_size:
            self.assertLess(time.monotonic(), deadline, str(path))
            time.sleep(0.05)
        return path

    def test_chrome_download(self):
        reports = ROOT / "reports"
        reports.mkdir(exist_ok=True)
        folder = Path(self.enterContext(TemporaryDirectory(dir=reports)))
        profile = self.enterContext(TemporaryDirectory())
        ledger = folder / "usage.jsonl"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            self.launch([
                sys.executable, "-c",
                "from checks.check_ui_legibility import serve; import sys; serve(int(sys.argv[1]), sys.argv[2])",
                str(listener.fileno()), str(folder / "http.jsonl"),
            ], pass_fds=(listener.fileno(),), env=dict(os.environ, AI_PROVIDER="mock", AI_USAGE_LEDGER=str(ledger)))
        self.launch([
            "google-chrome", "--headless=new", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking", "--window-size=1440,1000",
            f"--user-data-dir={profile}", "about:blank",
        ], stderr=subprocess.DEVNULL)
        port = self.wait_file(Path(profile) / "DevToolsActivePort").read_text().splitlines()[0]
        with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            target = next(t for t in json.load(response) if t["type"] == "page")
        trace = {key: [] for key in ("console_errors", "page_errors", "http_errors", "http_responses")}
        cdp = CDP(target["webSocketDebuggerUrl"], trace)
        self.addCleanup(cdp.sock.close)
        for domain in ("Page", "Runtime", "Network"):
            cdp.call(domain + ".enable")
        cdp.call("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(folder)})
        cdp.call("Page.navigate", {"url": base + "/"})

        def click(selector):
            node = f"document.querySelector({json.dumps(selector)})"
            cdp.wait(f"!!{node} && !{node}.disabled", timeout=8)
            cdp.js(node + ".click()")

        def key(name, code, modifiers=0):
            for event in ("keyDown", "keyUp"):
                cdp.call("Input.dispatchKeyEvent", dict(type=event, key=name, windowsVirtualKeyCode=code,
                                                        modifiers=modifiers, code="Enter" if code == 13 else "KeyQ"))

        def check_labels(*labels):
            text = cdp.js("document.body.innerText")
            self.assertNotRegex(text, r"(?i)\b(?:422|triage|cockpit|stage 00|json)\b")
            for label in labels:
                self.assertIn(label, text)

        click("#booksDoor")
        check_labels("Upload Trial Balance", "Close Raw Books", "Try Sample Client")
        click("#booksSample")
        cdp.wait('document.activeElement.matches(".triage-ledger-input")', timeout=8)
        check_labels("Needs Your Review", "2 items · ₹5,500.00 waiting for your sign-off")
        self.assertNotIn("WhatsApp Client Questions", cdp.js("document.body.innerText"))
        key("Enter", 13)
        self.assertIn("26AS", cdp.js('document.activeElement.closest("tr").innerText'))
        key("q", 81, 1)
        check_labels("WhatsApp Client Questions", "1 item · ₹500.00 waiting for your sign-off")
        click("#triageConfirmPostBtn")
        cdp.wait('document.querySelector(".tally-bar")?.innerText.includes("Diff ₹0.00")', timeout=8)
        check_labels("Balance Sheet", "Profit & Loss", "Cash Flow", "AS Schedules", "Bank Loan (CMA)")
        self.assertIn("Balance Sheet", cdp.js('document.querySelector(".doc-title").innerText'))
        click('[data-right-tab="pl"]')
        self.assertIn("Profit and Loss", cdp.js('document.querySelector(".doc-title").innerText'))
        click('[data-right-tab="cf"]')
        self.assertIn("Cash Flow", cdp.js('document.querySelector(".doc-title").innerText'))
        click("#exportPdfBtn")
        self.assertTrue(self.wait_file(folder / "Sahyadri_Learning_Private_Limited.pdf").read_bytes().startswith(b"%PDF"))
        click("#exportXlsxBtn")
        load_workbook(self.wait_file(folder / "Sahyadri_Learning_Private_Limited.xlsx")).close()
        click('[data-right-tab="schedules"]')
        self.assertEqual(cdp.js('document.querySelectorAll("[data-schedule]").length'), 8)
        click("#downloadSnapshot")
        opening = load_snapshot(self.wait_file(folder / "fy-opening.json").read_text())
        self.assertEqual(opening.net["Bank Account"], Decimal("1735000"))
        self.assertEqual(opening.net["Cash in Hand"], Decimal("5000"))
        click('[data-right-tab="cma"]')
        self.assertIn("4.80", cdp.js('document.querySelector(".books-paper").innerText'))
        click("#downloadCma")
        workbook = load_workbook(self.wait_file(folder / "cma.xlsx"))
        self.assertEqual(workbook.sheetnames, list(FORMS))
        workbook.close()
        click("#navTriageBtn")
        cdp.wait('document.querySelector("#triagePostedResult")?.innerText.includes("Drift ₹0.00")', timeout=5)
        click("#navDashboardBtn")
        click("#booksDoor")
        click("#booksTemplate")
        template = self.wait_file(folder / "books-template.json")
        payload = json.loads(template.read_text())
        payload["bank"]["rows"].pop()
        payload["bank"]["closing"] = "1740000"
        payload["form26as"] = payload["tds_books"]
        payload["entity_name"] = "Imported books"
        template.write_text(json.dumps(payload))
        root = cdp.call("DOM.getDocument")["root"]["nodeId"]
        upload = cdp.call("DOM.querySelector", dict(nodeId=root, selector="#booksUpload"))["nodeId"]
        cdp.call("DOM.setFileInputFiles", dict(nodeId=upload, files=[str(template)]))
        cdp.wait('document.querySelector(".doc-entity")?.textContent.includes("Imported books")', timeout=8)
        self.assertEqual(trace["page_errors"] + trace["console_errors"], [])
        self.assertEqual([(r.get("url"), r.get("status")) for r in trace["http_errors"]], [(base + CLOSE, 422)])
        responses = [(r["url"], r["status"]) for r in trace["http_responses"]]
        self.assertIn((base + CLOSE, 200), responses)
        self.assertIn((base + "/api/credit/spread/excel", 200), responses)
        self.assertFalse(ledger.exists() and ledger.stat().st_size)
