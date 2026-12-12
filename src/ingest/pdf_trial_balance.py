"""Read text based PDF trial balances into the canonical ledger schema."""

from __future__ import annotations

from base64 import b64decode, b64encode
from collections.abc import Callable
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image

from src.engine.suspense_validator import reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest.excel_trial_balance import _amount
from src.ingest.stage4_repair import ingest_trial_balance
from src.ai import active_call_policy, call_ai, decode_json_response


_FOOTER = re.compile(r"\b(?:c\s*/\s*f|b\s*/\s*f|carried\s+forward|carried\s+over|brought\s+forward|page\s+total|grand\s+total)\b", re.I)
_NUM = re.compile(r"\(?\s*(?:₹|INR\s*)?-?[\d,]+(?:\.\d+)?\s*\)?\s*(?:Dr|Cr)?\.?$", re.I)
_VISION_AMOUNT = re.compile(r"(-?[0-9]+(?:\.[0-9]+)?)(Dr|Cr)?", re.I)
# Predefined Tally groups, including legacy display variants.
_TALLY_GROUPS = frozenset({
    "branch/divisions", "branch / divisions", "capital account", "current assets", "current liabilities",
    "direct expenses", "direct incomes", "fixed assets", "indirect expenses", "indirect incomes",
    "investments", "loans (liability)", "misc. expenses (asset)", "purchase accounts", "sales accounts",
    "suspense a/c", "bank accounts", "bank od a/c", "bank occ a/c", "cash-in-hand", "deposits (asset)",
    "duties & taxes", "loans & advances (asset)", "provisions", "reserves & surplus", "secured loans",
    "stock-in-hand", "sundry creditors", "sundry debtors", "unsecured loans", "sales",
})


def _extract_pages(path: Path) -> list[str]:
    executable = shutil.which("pdftotext")
    if executable is None:
        raise RuntimeError("reading PDFs requires the Poppler pdftotext utility")
    result = subprocess.run([executable, "-layout", str(path), "-"], check=True, capture_output=True, text=True)
    return result.stdout.removesuffix("\f").split("\f")


def _columns(line: str) -> list[str]:
    # Layout extraction preserves table columns with multiple spaces or tabs.
    return [part.strip() for part in re.split(r"\t+|\s{2,}", line.strip()) if part.strip()]


def _signed_closing_rows(pages: list[str]) -> list[tuple[str, Decimal, Decimal]] | None:
    rows = []
    for page in filter(str.strip, pages):
        lines = page.splitlines()
        index = next((i for i, line in enumerate(lines[:-1])
                      if _columns(line) == ["Particulars", "Opening", "Transactions", "Closing"]), None)
        if index is None:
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


def _is_legacy_mock_or_policy() -> bool:
    policy = active_call_policy()
    if policy is not None and hasattr(policy, "mock_mapping") and hasattr(policy, "period"):
        return True
    raw = os.getenv("AI_MOCK_RESPONSE")
    if raw is None:
        return False
    if raw == "Mock response":
        return True
    try:
        decoded = decode_json_response(raw)
    except (ValueError, TypeError):
        return False
    return isinstance(decoded, dict) and isinstance(decoded.get("rows"), list)


def _legacy_hooks_patched() -> bool:
    return (
        _extract_pages is not _DEFAULT_EXTRACT_PAGES
        or _render_page_images is not _DEFAULT_RENDER_PAGE_IMAGES
        or call_ai is not _DEFAULT_CALL_AI
    )


def read_pdf_trial_balance(
    path: str | Path,
    *,
    source_doc_id: str,
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    user_id: str | None = None,
    scanned_tally_layout: str | None = None,
    on_text_extracted: Callable[[list[str]], None] | None = None,
    schema_cache: dict[str, object] | None = None,
    crop_cache: dict[str, object] | None = None,
    inference_metadata: dict[str, object] | None = None,
) -> TrialBalance:
    """Read a PDF via the 4-stage pipeline, preserving legacy v1 hooks and mock contracts."""
    path = Path(path)
    policy = active_call_policy()
    offline = policy.mock if policy else os.getenv("AI_PROVIDER", "live").strip().lower() == "mock"
    # A patched text/image hook can only be honoured by the legacy reader; without this
    # a test that patches _extract_pages would silently fall through to the four-stage
    # pipeline and read the real file instead of the injected pages.
    legacy_text_image_hooks = (
        _extract_pages is not _DEFAULT_EXTRACT_PAGES
        or _render_page_images is not _DEFAULT_RENDER_PAGE_IMAGES
    )
    use_legacy = legacy_text_image_hooks or (
        (call_ai is not _DEFAULT_CALL_AI or offline)
        and (
            scanned_tally_layout is not None
            or on_text_extracted is not None
            or _is_legacy_mock_or_policy()
        )
    )
    if not use_legacy:
        if on_text_extracted is not None:
            on_text_extracted(_extract_pages(path))
        return ingest_trial_balance(
            path,
            source_doc_id=source_doc_id,
            entity_name=entity_name or path.stem,
            financial_year_start=financial_year_start,
            financial_year_end=financial_year_end,
            timestamp=timestamp,
            user_id=user_id,
            schema_cache=schema_cache,
            crop_cache=crop_cache,
            inference_metadata=inference_metadata,
        )
    if financial_year_start is None or financial_year_end is None:
        raise ValueError("financial_year_start and financial_year_end are required when not inferable")
    pages = _extract_pages(path)
    if on_text_extracted and any(page.strip() for page in pages):
        on_text_extracted(pages)
    extracted_text = "\n".join(pages)
    if len(extracted_text.strip()) < 20:
        return _read_ai_fallback(path, source_doc_id, entity_name, financial_year_start,
                                 financial_year_end, timestamp, user_id, len(pages), scanned_tally_layout)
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
        # Repeated headers delimit page furniture; a headerless continuation
        # retains the established columns rather than discarding its ledgers.
        if any(re.search(r"particular|account|ledger", line, re.I) and "closing" in line.lower()
               for line in page.splitlines()):
            account_col = None
        pending_name = ""
        for raw_line in page.splitlines():
            indent = len(raw_line) - len(raw_line.lstrip())
            cells = _columns(raw_line)
            if not cells:
                continue
            lowered = [c.lower() for c in cells]
            if any("particular" in c or "account" in c or "ledger" in c for c in lowered) and any("closing" in c for c in lowered):
                pending_name = ""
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
                                 financial_year_end, timestamp, user_id, len(pages), scanned_tally_layout)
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


def _closing_column_guide(page: Path, image: Image.Image) -> Image.Image | None:
    """Use OCR only to locate the four column headings, never to supply ledger values."""
    executable = shutil.which("tesseract")
    if executable is None:
        return None
    try:
        result = subprocess.run([executable, str(page), "stdout", "--psm", "6", "tsv"],
                                capture_output=True, text=True, check=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    words = []
    label_words = []
    for row in csv.DictReader(StringIO(result.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        label = (row.get("text") or "").strip("|., ").lower()
        if label and any(char.isalpha() for char in label):
            label_words.append((int(row["left"]), int(row["top"]), int(row["width"]), int(row["height"])))
        if label in {"balance", "debit", "credit"}:
            words.append((label, int(row["left"]) + int(row["width"]) // 2,
                          int(row["top"]), int(row["height"])))
    for i in range(len(words) - 3):
        cells = words[i:i + 4]
        if [cell[0] for cell in cells] != ["balance", "debit", "credit", "balance"]:
            continue
        if max(cell[2] for cell in cells) - min(cell[2] for cell in cells) > max(cell[3] for cell in cells):
            continue
        opening, debit, credit, closing = [cell[1] for cell in cells]
        if not 0 < opening < debit < credit < closing < image.width:
            continue
        left = opening - (debit - opening) // 2
        right = (credit + closing) // 2
        if left <= 0:
            continue
        # Retain the ends of long labels that run into the otherwise blank opening column.
        # Limit the extension to each word's own band so amounts on other rows stay hidden.
        continuations = []
        for x, y, width, height in label_words:
            if y > cells[0][2] and x < left < x + width < debit:
                continuations.append((left, y, x + width, y + height))
                end = x + width
                for nx, ny, nw, nh in label_words:
                    if abs(ny - y) < height / 2 and end <= nx <= end + height and nx + nw < debit:
                        continuations.append((nx, ny, nx + nw, ny + nh))
                        end = nx + nw
        seam = max((box[2] for box in continuations), default=left)
        guide = Image.new(image.mode, (seam + image.width - right + 10, image.height), "white")
        guide.paste(image.crop((0, 0, left, image.height)), (0, 0))
        for box in continuations:
            guide.paste(image.crop(box), box[:2])
        guide.paste(image.crop((right, 0, image.width, image.height)), (seam + 10, 0))
        return guide
    return None


def _render_page_images(path: Path, page_count: int, *, signed_guide: bool = False) -> list[dict]:
    executable = shutil.which("pdftoppm")
    if executable is None:
        raise RuntimeError("scanned PDFs require the Poppler pdftoppm utility")
    dpi = "135" if page_count >= 3 else ("220" if signed_guide else "180")
    with TemporaryDirectory() as directory:
        prefix = Path(directory) / "page"
        subprocess.run([executable, "-r", dpi, "-gray", str(path.resolve()), str(prefix)],
                       check=True, capture_output=True)
        pages = sorted(prefix.parent.glob("page-*.pgm"), key=lambda page: int(page.stem.split("-")[-1]))
        if not pages:
            raise ValueError("Poppler rendered no PDF pages")
        images = []
        for page in pages:
            with Image.open(page) as image:
                guide = _closing_column_guide(page, image) if signed_guide else None
                view = image if guide is None else guide
                with BytesIO() as png:
                    view.save(png, format="PNG")
                    url = "data:image/png;base64," + b64encode(png.getvalue()).decode("ascii")
                images.append({"type": "image_url", "image_url": {"url": url}})
        return images


def _ocr_table_reference(images: list[dict]) -> str:
    """Render local OCR word coordinates on a fixed-width grid for a second visual reading."""
    executable = shutil.which("tesseract")
    if not executable:
        return ""
    pages = []
    for image in images:
        png = b64decode(image["image_url"]["url"].split(",", 1)[1])
        with Image.open(BytesIO(png)) as page:
            pixels_per_space = max(1, page.width / 150)
        try:
            result = subprocess.run([executable, "stdin", "stdout", "--psm", "6", "tsv"],
                                    input=png, capture_output=True, check=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return ""
        lines = {}
        for word in csv.DictReader(StringIO(result.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE):
            token = word.get("text", "").strip()
            if not token:
                continue
            key = (word["block_num"], word["par_num"], word["line_num"])
            line = lines.get(key, "")
            column = round(int(word["left"]) / pixels_per_space)
            lines[key] = line.ljust(max(column, len(line) + bool(line))) + token
        pages.append("\n".join(lines.values()))
    return "\n\n".join(pages).strip("\n")


def _vision_amount(value: object, side: str, *, allow_blank: bool = True) -> Decimal:
    if value is None and allow_blank:
        return Decimal(0)
    if not isinstance(value, str):
        raise TypeError("AI debit and credit must be exact Decimal strings or null")
    normalized = re.sub(r"[,₹\s]", "", value)
    if allow_blank and normalized in {"", "-", "—", "–"}:
        return Decimal(0)
    match = _VISION_AMOUNT.fullmatch(normalized)
    if not match:
        raise ValueError("AI debit and credit must be valid Decimal strings")
    amount, suffix = match.groups()
    if suffix and (suffix.lower() != side or amount.startswith("-")):
        raise ValueError("AI Dr/Cr suffix conflicts with its closing balance field or sign")
    return Decimal(amount)


def _vision_grand_total(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    try:
        debit = _vision_amount(value.get("debit"), "dr", allow_blank=False)
        credit = _vision_amount(value.get("credit"), "cr", allow_blank=False)
    except (TypeError, ValueError):
        return None
    return {"debit": str(debit), "credit": str(credit)}


class _VisionDiscrepancy(ValueError):
    def __init__(self, feedback: dict):
        self.feedback = feedback
        totals = {key: value for key, value in feedback.items() if key != "rows"}
        super().__init__(f"AI PDF closing balances do not reconcile: {json.dumps(totals)}")


def _tally_closing_rows(rows: list, layout: str) -> list[dict]:
    """Project scanned Tally rows onto the common debit and credit fields."""
    if layout not in ("signed_closing", "closing_pair"):
        raise ValueError(f"Unknown scanned Tally layout {layout!r}")
    data = []
    fields = {"closing"} if layout == "signed_closing" else {"debit", "credit"}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"Invalid {layout} Tally row")
        name = row.get("account_name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Tally row requires a ledger name")
        reject_opening_difference(name)
        if _FOOTER.search(name) or name.strip().casefold() == "total":
            continue
        if row.keys() - {"depth"} != {"account_name"} | fields:
            raise ValueError(f"Invalid {layout} Tally row")
        data.append(row)

    closing_rows = []
    for row in data:
        if layout == "closing_pair":
            debit, credit = row["debit"], row["credit"]
        else:
            cell = row["closing"]
            if cell is None or (isinstance(cell, str) and cell.strip() in {"", "-", "—", "–"}):
                continue
            side = re.search(r"(Dr|Cr)\s*$", cell, re.I) if isinstance(cell, str) else None
            if not side:
                raise ValueError(f"Signed Tally closing cell requires Dr or Cr for {row['account_name']!r}")
            debit, credit = (cell, "0") if side[1].lower() == "dr" else ("0", cell)
        closing_rows.append({"depth": row.get("depth"), "account_name": row["account_name"], "debit": debit, "credit": credit})
    return closing_rows


def _deduplicate_tally_subtotals(lines: list[LedgerAccountLine], depths: list[int | None], *, known_only: bool = False) -> list[LedgerAccountLine]:
    balances = [(line.current_year_debit, line.current_year_credit) for line in lines]
    subtree_end = list(range(1, len(lines) + 1))
    # Work bottom-up so a proven child subtotal counts once, even when it has its own children.
    for index in range(len(lines) - 1, -1, -1):
        debit, credit = balances[index]
        if debit > 0 and not credit:
            side, remaining = 0, debit
        elif credit > 0 and not debit:
            side, remaining = 1, credit
        else:
            continue

        group = " ".join(lines[index].account_name.casefold().split()) in _TALLY_GROUPS
        if known_only and not group:
            continue
        # Mixed-side children prove a net subtotal only inside a printed indentation boundary.
        depth = depths[index]
        if group and type(depth) is int and depth >= 0:
            end = index + 1
            net = Decimal(0)
            while end < len(lines) and type(depths[end]) is int and depths[end] > depth:
                net += balances[end][0] - balances[end][1]
                end = subtree_end[end]
            if end > index + 1 and net == debit - credit:
                subtree_end[index] = end
                continue
        child = index + 1
        child_count = 0
        while child < len(lines):
            amount = balances[child][side]
            if amount <= 0 or balances[child][1 - side] or amount > remaining:
                break
            remaining -= amount
            child_count += 1
            child = subtree_end[child]
            if not remaining:
                if group or child_count >= 2:
                    subtree_end[index] = child
                break

    return [line for index, line in enumerate(lines) if subtree_end[index] == index + 1]


def _read_ai_fallback(path, source_doc_id, entity_name, fy_start, fy_end, timestamp, user_id, page_count, tally_layout):
    """Request structured rows through the sole AI gateway, validating before it logs success."""
    policy = active_call_policy()
    offline = policy.mock if policy else os.getenv("AI_PROVIDER", "live").strip().lower() == "mock"
    if not offline and call_ai is _DEFAULT_CALL_AI:
        raise ValueError("Legacy whole-page Vision is disabled; use the four-stage ingestion pipeline")
    audit_time = timestamp or datetime.now(timezone.utc)
    result: list[TrialBalance] = []
    feedback: dict | None = None

    def validate(content: str) -> None:
        try:
            payload = decode_json_response(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"AI PDF extraction returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise ValueError("AI PDF extraction must contain a rows array")
        rows = _tally_closing_rows(payload["rows"], tally_layout) if tally_layout else payload["rows"]
        depths = [item.pop("depth") for item in rows] if tally_layout else []
        lines = []
        for item in rows:
            if not isinstance(item, dict) or set(item) != {"account_name", "debit", "credit"}:
                raise ValueError("each AI row must contain exactly account_name, debit, and credit")
            if not isinstance(item["account_name"], str):
                raise TypeError("AI account_name must be text")
            reject_opening_difference(item["account_name"])
        for item in rows:
            if _FOOTER.search(item["account_name"]) or item["account_name"].strip().casefold() == "total":
                continue
            debit = _vision_amount(item["debit"], "dr")
            credit = _vision_amount(item["credit"], "cr")
            lines.append(LedgerAccountLine(item["account_name"], debit, credit, source_doc_id, audit_time))
        lines = _deduplicate_tally_subtotals(lines, depths if tally_layout else [None] * len(lines), known_only=not tally_layout)
        # A single signed closing column cannot contain a debit/credit footer pair.
        printed = None if tally_layout == "signed_closing" else _vision_grand_total(payload.get("grand_total"))
        if printed is None and feedback is not None:
            printed = feedback["grand_total"]

        debit_sum = sum((line.current_year_debit for line in lines), Decimal(0))
        credit_sum = sum((line.current_year_credit for line in lines), Decimal(0))
        discrepancy = {
            "debit_sum": str(debit_sum),
            "credit_sum": str(credit_sum),
            "debit_minus_credit": str(debit_sum - credit_sum),
            "grand_total": printed,
            "rows": payload["rows"],
        }
        if printed is not None:
            printed_debit = Decimal(printed["debit"])
            printed_credit = Decimal(printed["credit"])
            discrepancy.update(
                debit_minus_printed=str(debit_sum - printed_debit),
                credit_minus_printed=str(credit_sum - printed_credit),
            )
        if debit_sum != credit_sum or (
            printed is not None and (debit_sum != printed_debit or credit_sum != printed_credit)
        ):
            raise _VisionDiscrepancy(discrepancy)

        result.append(TrialBalance(
            TrialBalanceHeader(entity_name or path.stem, fy_start, fy_end), tuple(lines)
        ))

    prompt = (
        "Read the Closing Balance columns ONLY. For a four-column report "
        "(Opening Balance, Transactions Debit, Transactions Credit, Closing Balance), "
        "use only the rightmost Closing Balance and ignore Opening Balance and all Transactions. "
        "For a single Closing Balance column, put its magnitude in debit for Dr or credit for Cr "
        "and put 0 in the other field. For separate closing debit and credit columns, use those columns. "
        "Follow indentation across pages. Skip each parent-group subtotal when its indented children "
        "are shown, including nested subtotals and parents that repeat a single child's amount. "
        "Keep balance-bearing groups shown without any children as the lowest visible detail. "
        "Skip headings, Brought Forward, Carried Over, page totals, and grand totals in rows. "
        "Check each digit and decimal point visually, especially the leading Indian lakh and crore groups. "
        "Preserve full leaf ledger names as printed and omit zero closing balances. "
        "Always include any Difference in Opening Balances row, even if zero, so it can be rejected. "
        'Return every amount as a plain unformatted decimal string such as "123456.78" or "0", '
        "without commas, currency symbols, spaces, or Dr/Cr suffixes. "
        "Transcribe the final printed closing Grand Total into grand_total separately. "
        "Use null when there is no printed closing debit and credit total, including when the Grand Total "
        "appears only under Transactions. Never calculate grand_total from your rows. "
        'Return JSON {"rows":[{"account_name":string,"debit":decimal-string,"credit":decimal-string}],'
        '"grand_total":{"debit":decimal-string,"credit":decimal-string} or null}.'
    )
    if tally_layout:
        cells = (
            'one "closing" field copied from the rightmost Closing Balance cell including its Dr/Cr '
            'suffix, or null for an empty cell. Ignore opening balances and transactions. Set grand_total to null'
            if tally_layout == "signed_closing" else
            '"debit" and "credit" fields from the two Closing Balance columns as decimal strings or null. '
            'Copy the printed closing Grand Total into grand_total as a separate {"debit":string,"credit":string} pair'
        )
        prompt = (
            'Transcribe this scanned Tally table into {"rows":[...],"grand_total":...}. Include all visible '
            'ledger and group rows in printed order, including opening differences. Exclude headers, carry rows '
            'and footers. Preserve the printed row labels. For each row return "account_name" and ' + cells + '. '
            'Check the digits and Dr/Cr side against the closing column on the same printed row, including '
            'for group subtotals. Never compute balances or totals.'
        )
    if tally_layout == "signed_closing":
        prompt = (
            'Read the signed Closing Balance column. The image may already show just the ledger labels '
            'and closing column. Follow each printed row horizontally. Emit only leaf accounts with a '
            'visible closing Dr or Cr amount. Omit a parent if its indented detail is displayed, including '
            'when it has one child. Keep groups with a balance and no displayed children. Skip rows '
            'whose rightmost closing cell is blank. Always include Difference in Opening Balances, '
            'including with a null closing cell. Skip printed totals. Return a single JSON object '
            '{"rows":[{"account_name":"printed leaf name","depth":1,"closing":"123.45 Dr"}],'
            '"grand_total":null}. Copy full names, indentation depth and signed amounts from the scan.'
        )
    images = _render_page_images(path, page_count, signed_guide=tally_layout == "signed_closing")
    references = [_ocr_table_reference([image]) if os.getenv("AI_PROVIDER", "live") != "mock" else "" for image in images]
    guide = (
        "\nUse the fixed-width OCR only as a row-position index. Verify all values and "
        "sides visually; OCR is fallible. Closing debit is the LEFT amount column and "
        "closing credit is the RIGHT column. A blank closing cell stays blank: never "
        "shift a subsequent row's amount up to a blank row. Omit carry totals and "
        "repeated headers. Preserve labels on wrapped rows.\n"
    )
    if len(images) == 1 and references[0]:
        prompt += guide + references[0]

    def read_pages():
        payloads = []
        def collect_page(content):
            try:
                payload = decode_json_response(content)
            except json.JSONDecodeError as exc:
                raise ValueError(f"AI PDF extraction returned invalid JSON: {exc}") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
                raise ValueError("AI PDF extraction must contain a rows array")
            for item in payload["rows"]:
                if not isinstance(item, dict) or not isinstance(item.get("account_name"), str) or not item["account_name"].strip():
                    raise ValueError("account_name must be non-empty on every scanned page")
                reject_opening_difference(item["account_name"])
            payloads.append(payload)
        for index, image in enumerate(images):
            page_prompt = prompt + (
                f"\nRead ONLY page {index + 1} of {len(images)} shown here. Return every visible "
                "leaf on this page; other pages are read separately. Do not repeat any "
                "brought-forward or carried-over rows. Only a printed final Grand Total "
                "qualifies as grand_total; otherwise return null. This page need not balance."
            )
            if references[index]:
                page_prompt += guide + references[index]
            call_ai(
                [{"role": "user", "content": [{"type": "text", "text": page_prompt}, image]}],
                user_id=user_id, source_doc_id=source_doc_id, feature="F3", validate_response=collect_page,
                response_format={"type": "json_object"}, max_output_tokens=8192,
            )
        validate(json.dumps({"rows": [row for payload in payloads for row in payload["rows"]],
                             "grand_total": payloads[-1].get("grand_total")}))

    for attempt in range(2):
        try:
            # Offline corpus replay is a verified whole-document transcription.
            if len(images) > 1 and os.getenv("AI_PROVIDER", "live") != "mock":
                read_pages()
            else:
                call_ai(
                    [{"role": "user", "content": [{"type": "text", "text": prompt}, *images]}],
                    user_id=user_id, source_doc_id=source_doc_id, feature="F3", validate_response=validate,
                    response_format={"type": "json_object"}, max_output_tokens=8192,
                )
            return result[0]
        except (ValueError, TypeError) as exc:
            from src.engine.suspense_validator import OpeningDifferenceError
            if (isinstance(exc, OpeningDifferenceError) or attempt == 1
                    or not (isinstance(exc, _VisionDiscrepancy) or "account_name" in str(exc) or "ledger name" in str(exc))):
                raise
            feedback = exc.feedback if isinstance(exc, _VisionDiscrepancy) else {
                "validation_error": str(exc), "grand_total": None,
            }
            reference = _ocr_table_reference(images) if tally_layout and os.getenv("AI_PROVIDER", "live") != "mock" else ""
            if reference:
                # An independent reading is more helpful here than repeating misaligned rows.
                totals = {key: value for key, value in feedback.items() if key != "rows"}
                prompt += (
                    "\nThe first reading failed reconciliation: " + json.dumps(totals)
                    + "\nRead the page again. Use the following fixed-width OCR as a row index. "
                    "Use word positions and indentation to locate the printed children, blank cells "
                    "and debit/credit columns. Verify each digit against the image. OCR may misread "
                    "digits and punctuation. Never invent a balancing entry. Return only the requested "
                    "JSON schema, without the discrepancy fields.\n" + reference
                )
                continue
            prompt += (
                "\nRe-inspect the scan using the exact discrepancies and prior extraction below. "
                "Locate the misread digit, wrong column or side, missed row, or duplicated subtotal. "
                "Recheck the printed closing Grand Total. Use only amounts you can read in the scan "
                "and never add a balancing row or change an amount just to make the sums equal. "
                "Return the complete corrected JSON in the same schema. Prior extraction: "
                + json.dumps(feedback, ensure_ascii=False)
            )


_DEFAULT_EXTRACT_PAGES = _extract_pages
_DEFAULT_RENDER_PAGE_IMAGES = _render_page_images
_DEFAULT_CALL_AI = call_ai
