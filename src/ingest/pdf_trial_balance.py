"""Read text based PDF trial balances into the canonical ledger schema."""

from __future__ import annotations

from base64 import b64encode
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image

from src.engine.suspense_validator import reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest.excel_trial_balance import _amount
from src.ai import call_ai


_FOOTER = re.compile(r"\b(?:c\s*/\s*f|b\s*/\s*f|carried\s+forward|carried\s+over|brought\s+forward|page\s+total|grand\s+total)\b", re.I)
_NUM = re.compile(r"\(?\s*(?:₹|INR\s*)?-?[\d,]+(?:\.\d+)?\s*\)?\s*(?:Dr|Cr)?\.?$", re.I)
_VISION_AMOUNT = re.compile(r"(-?[0-9]+(?:\.[0-9]+)?)(Dr|Cr)?", re.I)


def _extract_pages(path: Path) -> list[str]:
    executable = shutil.which("pdftotext")
    if executable is None:
        raise RuntimeError("reading PDFs requires the Poppler pdftotext utility")
    result = subprocess.run([executable, "-layout", str(path), "-"], check=True, capture_output=True, text=True)
    return result.stdout.split("\f")


def _columns(line: str) -> list[str]:
    # Layout extraction preserves table columns with multiple spaces or tabs.
    return [part.strip() for part in re.split(r"\t+|\s{2,}", line.strip()) if part.strip()]


def _signed_closing_rows(pages: list[str]) -> list[tuple[str, Decimal, Decimal]] | None:
    rows = []
    for page in filter(str.strip, pages):
        lines = page.splitlines()
        for index, line in enumerate(lines[:-1]):
            if _columns(line) == ["Particulars", "Opening", "Transactions", "Closing"]:
                break
        else:
            return None
        subheader = lines[index + 1]
        if _columns(subheader) != ["Balance", "Debit", "Credit", "Balance"]:
            return None
        boundary = (subheader.index("Credit") + len("Credit") + subheader.rindex("Balance")) // 2
        for line in lines[index + 2:]:
            cells = _columns(line)
            if not cells or _FOOTER.search(line) or cells[0].startswith("continued"):
                continue
            name = cells[0]
            reject_opening_difference(name)
            closing = cells[-1] if len(cells) > 1 and len(line.rstrip()) > boundary else ""
            if closing and not re.fullmatch(r"[\d,]+(?:\.\d+)?\s+(?:Dr|Cr)", closing, re.I):
                return None
            value = _amount(closing) if closing else Decimal(0)
            rows.append((len(line) - len(line.lstrip()), name, value))
    return [
        (name, max(value, Decimal(0)), max(-value, Decimal(0)))
        for index, (indent, name, value) in enumerate(rows)
        if value and (index + 1 == len(rows) or rows[index + 1][0] <= indent)
    ]


def read_pdf_trial_balance(
    path: str | Path,
    *,
    source_doc_id: str,
    entity_name: str | None = None,
    financial_year_start: date,
    financial_year_end: date,
    timestamp: datetime | None = None,
    user_id: str | None = None,
) -> TrialBalance:
    """Read a PDF deterministically first, using the AI gateway only as a fallback."""
    path = Path(path)
    pages = _extract_pages(path)
    extracted_text = "\n".join(pages)
    if len(extracted_text.strip()) < 20:
        return _read_ai_fallback(path, source_doc_id, entity_name, financial_year_start,
                                 financial_year_end, timestamp, user_id)
    if not pages:
        raise ValueError("PDF has no pages")
    signed = _signed_closing_rows(pages)
    if signed:
        audit_time = timestamp or datetime.now(timezone.utc)
        lines = tuple(LedgerAccountLine(name, debit, credit, source_doc_id, audit_time)
                      for name, debit, credit in signed)
        return TrialBalance(TrialBalanceHeader(entity_name or path.stem, financial_year_start, financial_year_end), lines)
    rows: list[tuple[str, Decimal, Decimal, int]] = []
    account_col = closing_debit_col = closing_credit_col = None
    opening_columns = False
    pending_name = ""
    pending_indent = 0
    for page in pages:
        for raw_line in page.splitlines():
            indent = len(raw_line) - len(raw_line.lstrip())
            cells = _columns(raw_line)
            if not cells:
                continue
            lowered = [c.lower() for c in cells]
            if any("particular" in c or "account" in c or "ledger" in c for c in lowered) and any("closing" in c for c in lowered):
                account_col = next(i for i, c in enumerate(lowered) if any(x in c for x in ("particular", "account", "ledger")))
                opening_columns = any("opening" in c or "transaction" in c for c in lowered)
                closing = next(i for i, c in enumerate(lowered) if "closing" in c)
                # Supports either a single signed Closing Balance or separate Dr/Cr subcolumns.
                if closing + 1 < len(cells) and closing + 2 < len(cells) and lowered[closing + 1] in {"dr", "debit"} and lowered[closing + 2] in {"cr", "credit"}:
                    closing_debit_col, closing_credit_col = closing + 1, closing + 2
                elif opening_columns:
                    # Merged multi-row headings collapse to section labels in layout text;
                    # the closing debit/credit pair is the final pair on each data row.
                    closing_debit_col, closing_credit_col = -2, -1
                else:
                    closing_debit_col, closing_credit_col = closing, None
                continue
            if account_col is not None and all(c in {"dr", "cr", "debit", "credit"} for c in lowered):
                continue
            joined = " ".join(cells)
            if _FOOTER.search(joined):
                pending_name = ""
                continue
            if account_col is None:
                continue
            if len(cells) <= account_col:
                continue
            name = cells[account_col]
            if not name or name.lower() in {"particulars", "account name", "ledger name"}:
                continue
            if name.lower() in {"dr", "cr", "debit", "credit"}:
                continue
            # Continuation lines have no amounts; retain them for the next amount row.
            if not any(_NUM.fullmatch(cell) or cell in {"-", "—", "–"} for cell in cells[account_col + 1:]):
                if not pending_name or indent == pending_indent:
                    pending_name = f"{pending_name} {name}".strip()
                else:
                    pending_name = name
                pending_indent = indent
                continue
            if pending_name and pending_indent == indent:
                name = f"{pending_name} {name}".strip()
            pending_name = ""
            tail = cells[account_col + 1:]
            if not tail:
                continue
            if closing_credit_col is not None:
                # Header columns are relative to the account column. Ignore opening and transaction values.
                d_idx, c_idx = ((closing_debit_col, closing_credit_col) if closing_debit_col < 0
                                else (closing_debit_col - account_col - 1, closing_credit_col - account_col - 1))
                if (closing_debit_col >= 0 and min(d_idx, c_idx) < 0) or max(d_idx, c_idx) >= len(tail):
                    continue
                debit, credit = _amount(tail[d_idx]), _amount(tail[c_idx])
            else:
                idx = closing_debit_col - account_col - 1
                if idx < 0 or idx >= len(tail):
                    continue
                value = _amount(tail[idx])
                debit, credit = (Decimal(0), abs(value)) if value < 0 else (value, Decimal(0))
            # Skip likely parent subtotals when they have no amount-bearing descendants is impossible
            # to infer from PDF semantics; an indented parent with children is removed below.
            reject_opening_difference(name)
            rows.append((name, debit, credit, indent))
    if not rows:
        return _read_ai_fallback(path, source_doc_id, entity_name, financial_year_start,
                                 financial_year_end, timestamp, user_id)
    # PDFs often use indentation to distinguish group names; remove such groups when a deeper
    # indented account follows before the next peer.
    # Parent groups without numeric amounts were already treated as wrapped names; common group
    # subtotal labels are filtered by their following leaf rows when they carry a balance.
    leaves: list[tuple[str, Decimal, Decimal]] = []
    for index, row in enumerate(rows):
        name, debit, credit, indent = row
        has_child = index + 1 < len(rows) and rows[index + 1][3] > indent
        if not has_child:
            leaves.append((name, debit, credit))
    audit_time = timestamp or datetime.now(timezone.utc)
    lines = tuple(LedgerAccountLine(name, debit, credit, source_doc_id, audit_time) for name, debit, credit in leaves)
    return TrialBalance(TrialBalanceHeader(entity_name or path.stem, financial_year_start, financial_year_end), lines)


def _render_page_images(path: Path) -> list[dict]:
    executable = shutil.which("pdftoppm")
    if executable is None:
        raise RuntimeError("scanned PDFs require the Poppler pdftoppm utility")
    with TemporaryDirectory() as directory:
        prefix = Path(directory) / "page"
        # Letter and A4 pages fit within two 512px-wide vision tiles at 120 DPI.
        subprocess.run([executable, "-r", "120", "-gray", str(path.resolve()), str(prefix)],
                       check=True, capture_output=True)
        pages = sorted(prefix.parent.glob("page-*.pgm"), key=lambda page: int(page.stem.split("-")[-1]))
        if not pages:
            raise ValueError("Poppler rendered no PDF pages")
        images = []
        for page in pages:
            with Image.open(page) as image, BytesIO() as png:
                image.save(png, format="PNG")
                url = "data:image/png;base64," + b64encode(png.getvalue()).decode("ascii")
            images.append({"type": "image_url", "image_url": {"url": url}})
        return images


def _vision_amount(value: object, side: str) -> Decimal:
    if value is None:
        return Decimal(0)
    if not isinstance(value, str):
        raise TypeError("AI debit and credit must be exact Decimal strings or null")
    normalized = re.sub(r"[,₹\s]", "", value)
    if normalized in {"", "-", "—", "–"}:
        return Decimal(0)
    match = _VISION_AMOUNT.fullmatch(normalized)
    if not match:
        raise ValueError("AI debit and credit must be valid Decimal strings")
    amount, suffix = match.groups()
    if suffix and (suffix.lower() != side or amount.startswith("-")):
        raise ValueError("AI Dr/Cr suffix conflicts with its closing balance field or sign")
    return Decimal(amount)


def _read_ai_fallback(path, source_doc_id, entity_name, fy_start, fy_end, timestamp, user_id):
    """Request structured rows through the sole AI gateway, validating before it logs success."""
    audit_time = timestamp or datetime.now(timezone.utc)
    result: list[TrialBalance] = []

    def validate(content: str) -> None:
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"AI PDF extraction returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict) or set(payload) != {"rows"} or not isinstance(payload["rows"], list):
            raise ValueError("AI PDF extraction must be an object containing only a rows array")
        lines = []
        for item in payload["rows"]:
            if not isinstance(item, dict) or set(item) != {"account_name", "debit", "credit"}:
                raise ValueError("each AI row must contain exactly account_name, debit, and credit")
            if not isinstance(item["account_name"], str):
                raise TypeError("AI account_name must be text")
            reject_opening_difference(item["account_name"])
        for item in payload["rows"]:
            if _FOOTER.search(item["account_name"]) or item["account_name"].strip().casefold() == "total":
                continue
            debit = _vision_amount(item["debit"], "dr")
            credit = _vision_amount(item["credit"], "cr")
            lines.append(LedgerAccountLine(item["account_name"], debit, credit, source_doc_id, audit_time))
        result.append(TrialBalance(
            TrialBalanceHeader(entity_name or path.stem, fy_start, fy_end), tuple(lines)
        ))

    prompt = (
        "Read the Closing Balance columns ONLY. For a four-column report "
        "(Opening Balance, Transactions Debit, Transactions Credit, Closing Balance), "
        "use only the rightmost Closing Balance and ignore Opening Balance and all Transactions. "
        "For a single Closing Balance column, put its magnitude in debit for Dr or credit for Cr "
        "and put 0 in the other field. For separate closing debit and credit columns, use those columns. "
        "Skip headings, Brought Forward, Carried Over, page totals, grand totals, and parent-group subtotals. "
        "Preserve full leaf ledger names as printed and omit zero closing balances. "
        "Always include any Difference in Opening Balances row, even if zero, so it can be rejected. "
        'Return every amount as a plain unformatted decimal string such as "123456.78" or "0", '
        "without commas, currency symbols, spaces, or Dr/Cr suffixes. "
        'Return JSON {"rows":[{"account_name":string,"debit":decimal-string,"credit":decimal-string}]}.'
    )
    call_ai(
        [{"role": "user", "content": [{"type": "text", "text": prompt}, *_render_page_images(path)]}],
        user_id=user_id, source_doc_id=source_doc_id, feature="F3", validate_response=validate,
    )
    return result[0]
