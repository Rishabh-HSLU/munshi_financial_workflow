"""LlamaParse v2 tables and opt-in Datalab Lumen structured extraction."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .gateway import AIGatewayError, _decimal_env, active_call_policy, record_external_ocr_usage

DEFAULT_LLAMA_BASE_URL = "https://api.cloud.llamaindex.ai"
DEFAULT_LLAMA_TIER = "cost_effective"
DEFAULT_POLL_TIMEOUT_SECONDS = 180.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.5

# LlamaCloud pay-as-you-go is $1.50 per 1,000 credits. The v2 parse tiers use
# 3, 10, and 25 credits per page; contracted and Pro rates can be overridden.
_LLAMA_PARSE_USD_PER_PAGE = {
    "cost-effective": ("LLAMA_PARSE_COST_EFFECTIVE_USD_PER_PAGE", Decimal("0.0045")),
    "agentic": ("LLAMA_PARSE_AGENTIC_USD_PER_PAGE", Decimal("0.015")),
    "agentic-plus": ("LLAMA_PARSE_AGENTIC_PLUS_USD_PER_PAGE", Decimal("0.0375")),
}

_DATALAB_API = "https://www.datalab.to/api/v1"
_DATALAB_USD_PER_PAGE = {"fast": Decimal("0.0015"), "balanced": Decimal("0.005625")}

_DATALAB_COLUMNS = {
    "opening": "Single signed or Dr/Cr-tagged opening balance",
    "opening_dr": "Split opening debit",
    "opening_cr": "Split opening credit",
    "tx_dr": "Period transactions debit",
    "tx_cr": "Period transactions credit",
    "closing_dr": "Closing debit, including Debit in a two-column trial balance",
    "closing_cr": "Closing credit, including Credit in a two-column trial balance",
    "closing_signed": "Single signed or Dr/Cr-tagged closing balance",
    "comparative_dr": "Prior period debit",
    "comparative_cr": "Prior period credit",
}
DATALAB_MONEY_FIELDS = tuple(_DATALAB_COLUMNS)
_DATALAB_ROW_PROPERTIES = {
    "account_name": {"type": "string", "description": "Verbatim row label, including opening differences."},
    "page_number": {"type": "integer", "minimum": 1, "description": "Physical PDF page, starting at 1."},
    "row_kind": {
        "type": "string",
        "enum": ["ledger", "group", "bf", "cf", "total", "grand_total", "header", "other"],
        "description": "Use group for subtotals, bf/cf for brought/carried forward and grand_total for the final total.",
    },
    "indent_level": {"type": "integer", "minimum": 0, "description": "Visual nesting depth, starting at 0."},
    "is_bold": {"type": "boolean"},
    **{key: {"type": "string", "description": label} for key, label in _DATALAB_COLUMNS.items()},
}
DATALAB_PAGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["entity_name", "fy_start", "fy_end", "starts_with_brought_forward", "printed_grand_total", "rows"],
    "properties": {
        "entity_name": {"type": "string"},
        "fy_start": {"type": "string", "description": "YYYY-MM-DD or empty string if absent."},
        "fy_end": {"type": "string", "description": "YYYY-MM-DD or empty string if absent."},
        "starts_with_brought_forward": {"type": "boolean"},
        "printed_grand_total": {
            "type": "array", "items": {"type": "string"}, "maxItems": 2,
            "description": "Printed closing debit and credit totals in order, or [] if absent. Exclude transaction totals.",
        },
        "rows": {
            "type": "array",
            "description": (
                "Copy every trial balance row across all pages in reading order, including groups, carries and totals. "
                "Transcribe amounts exactly with commas, signs, decimals, parentheses and Dr/Cr tags. "
                "Use empty strings for blank cells and absent columns. Never calculate or balance amounts."
            ),
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": _DATALAB_ROW_PROPERTIES, "required": list(_DATALAB_ROW_PROPERTIES),
            },
        },
    },
}


class TableOCRError(AIGatewayError):
    """Raised when an external Table-OCR backend fails or times out."""


class DatalabEmptyError(TableOCRError):
    """A completed, schema-valid Datalab job transcribed zero rows."""


def _is_mock_mode() -> bool:
    if os.getenv("AI_PROVIDER", "live").strip().lower() == "mock":
        return True
    policy = active_call_policy()
    return bool(policy is not None and getattr(policy, "mock", False))


def active_table_ocr_backend() -> str:
    """Return the configured Table-OCR backend name, or 'none' when disabled."""
    if _is_mock_mode():
        return "none"
    explicit = os.getenv("PDF_OCR_BACKEND", "").strip().lower()
    if explicit in {"none", "off", "disabled", "false", "0"}:
        return "none"
    if explicit:
        return explicit
    if os.getenv("LLAMA_CLOUD_API_KEY", "").strip():
        return "llamaparse"
    return "none"


def table_ocr_enabled() -> bool:
    """Return True when a live Table-OCR backend is configured and active."""
    return active_table_ocr_backend() != "none"


def _cache_path(pdf_bytes: bytes, backend: str, tier: str, *, schema: str = "") -> Path | None:
    """Include the structured contract in new keys, preserving existing Markdown cache paths."""
    if os.getenv("TABLE_OCR_CACHE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    cache_dir = Path(os.getenv("TABLE_OCR_CACHE_DIR", "reports/table_ocr_cache"))
    fingerprint = sha256(pdf_bytes)
    if schema:
        fingerprint.update(schema.encode("utf-8"))
    digest = fingerprint.hexdigest() if schema else fingerprint.hexdigest()[:24]
    return cache_dir / f"{backend}_{tier}_{digest}.json"


def _llamaparse_usd_per_page(tier: str) -> tuple[str, Decimal]:
    normalized = tier.strip().lower().replace("_", "-").replace(" ", "-")
    config = _LLAMA_PARSE_USD_PER_PAGE.get(normalized)
    if config is None:
        raise TableOCRError(
            f"Unsupported LlamaParse tier {tier!r}; expected cost-effective, agentic, or agentic-plus"
        )
    env_name, default_rate = config
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return normalized, default_rate
    try:
        rate = Decimal(raw)
    except InvalidOperation as exc:
        raise TableOCRError(f"{env_name} must be a positive Decimal, got {raw!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise TableOCRError(f"{env_name} must be a positive Decimal, got {raw!r}")
    return normalized, rate


def _record_llamaparse_usage(
    pdf_bytes: bytes, tier_name: str, tier_usd_rate: Decimal, pages: int, *,
    cache_hit: bool, status: str = "success",
) -> None:
    record_external_ocr_usage(
        user_id="system",
        source_doc_id=sha256(pdf_bytes).hexdigest(),
        model_name=f"llamaparse:{tier_name}",
        pages=pages,
        usd_cost_per_page=tier_usd_rate,
        cache_hit=cache_hit,
        status=status,
    )


def _http_json(
    url: str,
    *,
    method: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: float = 60.0,
) -> dict[str, object]:
    req = urllib.request.Request(url, data=body, method=method)
    for name, value in headers.items():
        if name.lower() == "x-api-key":
            req.add_unredirected_header(name, value)
        else:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise TableOCRError(f"Table-OCR HTTP {exc.code} from {url}: {detail}") from exc
    except (OSError, HTTPException) as exc:
        raise TableOCRError(f"Table-OCR network error calling {url}: {exc}") from exc
    if method == "DELETE":
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TableOCRError(f"Table-OCR returned invalid JSON from {url}") from exc
    if not isinstance(payload, dict):
        raise TableOCRError(f"Table-OCR expected JSON object from {url}")
    return payload


def _encode_multipart(
    filename: str, pdf_bytes: bytes, *, fields: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    boundary = f"----MunshiTableOCR{uuid.uuid4().hex}"
    chunks = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        for name, value in (fields or {"purpose": "parse"}).items()
    ]
    chunks.extend([
        f"--{boundary}\r\n".encode("ascii"),
        (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8"),
        pdf_bytes,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ])
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _parse_with_llamaparse(pdf_path: Path, pdf_bytes: bytes, *, tier: str) -> list[tuple[int, str]]:
    api_key = os.getenv("LLAMA_CLOUD_API_KEY", "").strip()
    if not api_key:
        raise TableOCRError("LLAMA_CLOUD_API_KEY is not set")
    base_url = os.getenv("LLAMA_CLOUD_BASE_URL", DEFAULT_LLAMA_BASE_URL).strip().rstrip("/")
    auth_headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }

    multipart_body, content_type = _encode_multipart(pdf_path.name, pdf_bytes)
    upload_payload = _http_json(
        f"{base_url}/api/v1/beta/files",
        method="POST",
        headers={**auth_headers, "Content-Type": content_type},
        body=multipart_body,
        timeout=90.0,
    )
    file_id = upload_payload.get("id")
    if not isinstance(file_id, str) or not file_id:
        raise TableOCRError(f"LlamaParse file upload returned no id: {upload_payload!r}")

    job_body = json.dumps({
        "file_id": file_id,
        "tier": tier,
        "version": "latest",
    }).encode("utf-8")
    job_payload = _http_json(
        f"{base_url}/api/v2/parse",
        method="POST",
        headers={**auth_headers, "Content-Type": "application/json"},
        body=job_body,
        timeout=60.0,
    )
    job_id = job_payload.get("id")
    if not isinstance(job_id, str) or not job_id:
        job_obj = job_payload.get("job")
        if isinstance(job_obj, dict) and isinstance(job_obj.get("id"), str):
            job_id = job_obj["id"]
    if not isinstance(job_id, str) or not job_id:
        raise TableOCRError(f"LlamaParse job creation returned no id: {job_payload!r}")

    deadline = time.monotonic() + float(os.getenv("TABLE_OCR_TIMEOUT_SEC", str(DEFAULT_POLL_TIMEOUT_SECONDS)))
    poll_url = f"{base_url}/api/v2/parse/{job_id}?expand=markdown"
    while True:
        result = _http_json(poll_url, method="GET", headers=auth_headers, timeout=60.0)
        job_info = result.get("job") if isinstance(result.get("job"), dict) else result
        status = str(job_info.get("status") or "").upper() if isinstance(job_info, dict) else ""
        if status in {"COMPLETED", "SUCCESS"}:
            markdown_obj = result.get("markdown")
            pages = markdown_obj.get("pages") if isinstance(markdown_obj, dict) else None
            if not isinstance(pages, list) or not pages:
                raise TableOCRError("LlamaParse completed with zero markdown pages")
            extracted: list[tuple[int, str]] = []
            for idx, page in enumerate(pages, start=1):
                if isinstance(page, dict):
                    pnum = page.get("page_number")
                    page_no = int(pnum) if isinstance(pnum, int) and pnum >= 1 else idx
                    md = str(page.get("markdown") or "")
                    extracted.append((page_no, md))
            return extracted
        if status in {"FAILED", "ERROR", "CANCELLED"}:
            err_msg = job_info.get("error_message") if isinstance(job_info, dict) else None
            raise TableOCRError(f"LlamaParse job {job_id} ended with status {status}: {err_msg}")
        if time.monotonic() >= deadline:
            raise TableOCRError(f"LlamaParse job {job_id} timed out after waiting")
        time.sleep(DEFAULT_POLL_INTERVAL_SECONDS)


def parse_pdf_tables(pdf_path: str | Path, *, backend: str | None = None, tier: str | None = None) -> list[tuple[int, str]]:
    """Parse a PDF into per-page Markdown/HTML tables via the active Table-OCR backend."""
    resolved_backend = (backend or active_table_ocr_backend()).strip().lower()
    if resolved_backend == "none":
        raise TableOCRError("Table-OCR backend is disabled")

    path = Path(pdf_path)
    pdf_bytes = path.read_bytes()
    resolved_tier = (tier or os.getenv("LLAMA_PARSE_TIER", DEFAULT_LLAMA_TIER)).strip() or DEFAULT_LLAMA_TIER
    tier_name = tier_usd_rate = None
    if resolved_backend == "llamaparse":
        tier_name, tier_usd_rate = _llamaparse_usd_per_page(resolved_tier)

    cached = _cache_path(pdf_bytes, resolved_backend, resolved_tier)
    if cached is not None and cached.is_file():
        cached_pages = None
        try:
            payload = json.loads(cached.read_text(encoding="utf-8"))
            if isinstance(payload, list) and payload:
                cached_pages = [(int(item["page"]), str(item["markdown"])) for item in payload]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if cached_pages is not None:
            if resolved_backend == "llamaparse":
                assert tier_name is not None and tier_usd_rate is not None
                _record_llamaparse_usage(
                    pdf_bytes, tier_name, tier_usd_rate, len(cached_pages), cache_hit=True,
                )
            return cached_pages

    if resolved_backend == "llamaparse":
        assert tier_name is not None and tier_usd_rate is not None
        # Fail closed before the external request if we cannot translate its
        # page charge into INR for the shared usage ledger.
        _decimal_env("USD_TO_INR_RATE", required=True)
        try:
            pages = _parse_with_llamaparse(path, pdf_bytes, tier=resolved_tier)
        except Exception:
            _record_llamaparse_usage(
                pdf_bytes, tier_name, tier_usd_rate, 0, cache_hit=False, status="failure",
            )
            raise
    else:
        raise TableOCRError(f"Unsupported PDF_OCR_BACKEND {resolved_backend!r}; expected 'llamaparse'")

    _record_llamaparse_usage(
        pdf_bytes, tier_name, tier_usd_rate, len(pages), cache_hit=False,
    )

    if cached is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(
                json.dumps([{"page": p, "markdown": m} for p, m in pages], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
    return pages


def _request_datalab(
    pdf_bytes: bytes, *, extraction_mode: str, schema: str, api_key: str,
) -> dict[str, object]:
    """Run one Extract job. The caller owns reconciliation and escalation."""
    try:
        timeout = float(os.getenv("TABLE_OCR_TIMEOUT_SEC", str(DEFAULT_POLL_TIMEOUT_SECONDS)))
    except ValueError as exc:
        raise TableOCRError("Invalid TABLE_OCR_TIMEOUT_SEC") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise TableOCRError("TABLE_OCR_TIMEOUT_SEC must be positive and finite")
    headers = {"X-API-Key": api_key, "Accept": "application/json"}
    body, content_type = _encode_multipart("document.pdf", pdf_bytes, fields={
        "extraction_mode": extraction_mode,
        "citation_granularity": "phrase",
        "page_schema": schema,
    })
    job = _http_json(
        f"{_DATALAB_API}/extract", method="POST", body=body,
        headers={**headers, "Content-Type": content_type}, timeout=90.0,
    )
    if job.get("success") is False:
        raise TableOCRError(f"Datalab submission failed: {job.get('error') or 'success=False'}")
    request_id = job.get("request_id")
    try:
        url = job.get("request_check_url")
        if not isinstance(url, str) or not url.strip():
            raise TableOCRError("Datalab returned no request_check_url")
        try:
            poll_url = urllib.parse.urljoin(f"{_DATALAB_API}/", url)
            parts = urllib.parse.urlsplit(poll_url)
        except ValueError as exc:
            raise TableOCRError("Invalid Datalab request_check_url") from exc
        if parts.scheme != "https" or parts.netloc not in {"www.datalab.to", "api.datalab.to", "datalab.to"}:
            raise TableOCRError("Untrusted Datalab request_check_url")
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            result = _http_json(poll_url, method="GET", headers=headers, timeout=min(60.0, remaining))
            status = result.get("status")
            if result.get("success") is False:
                raise TableOCRError(f"Datalab extraction failed: {result.get('error') or 'success=False'}")
            if status == "complete":
                return result
            if status not in ("pending", "queued", "processing", "running", "in_progress"):
                raise TableOCRError(f"Datalab extraction failed: {result.get('error') or status!r}")
            time.sleep(min(DEFAULT_POLL_INTERVAL_SECONDS, max(0, deadline - time.monotonic())))
        raise TableOCRError("Datalab extraction timed out")
    finally:
        if isinstance(request_id, str) and request_id:
            try:
                result_url = f"{_DATALAB_API}/results/{urllib.parse.quote(request_id, safe='')}"
                _http_json(result_url, method="DELETE", headers=headers, timeout=10.0)
            except TableOCRError:
                pass  # Retention cleanup must not mask the extraction result.


def _datalab_document(raw: object) -> dict[str, Any]:
    """Validate provider and cache data before any string coercion in Stage B."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise TableOCRError("Invalid Datalab extraction_schema_json") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        raise TableOCRError("Datalab extraction_schema_json has no rows array")
    if not isinstance(raw.get("starts_with_brought_forward", False), bool):
        raise TableOCRError("Datalab starts_with_brought_forward must be a boolean")
    for index, row in enumerate(raw["rows"]):
        if not isinstance(row, dict) or not isinstance(row.get("account_name"), str) or not row["account_name"].strip():
            raise TableOCRError(f"Datalab row {index} has no account_name")
        if row.get("row_kind", "ledger") not in _DATALAB_ROW_PROPERTIES["row_kind"]["enum"]:
            raise TableOCRError(f"Datalab row {index} has invalid row_kind")
        if not isinstance(row.get("is_bold", False), bool):
            raise TableOCRError(f"Datalab row {index} is_bold must be a boolean")
        for field in DATALAB_MONEY_FIELDS:
            if row.get(field) is not None and not isinstance(row[field], str):
                raise TableOCRError(f"Datalab row {index} {field} must be a money string")
    total = raw.get("printed_grand_total")
    if total is not None and total != []:
        # The provider sometimes emits a scalar, singleton, or totals for
        # multiple periods. Never guess a pair. The transcribed footer is
        # still available to Stage B, as are all of the original ledger rows.
        if not isinstance(total, list) or len(total) != 2:
            return {**raw, "printed_grand_total": []}
        if not all(isinstance(v, str) and v.strip() for v in total):
            raise TableOCRError("Datalab printed_grand_total pair must contain two money strings")
    return raw


def extract_datalab_pdf(
    pdf_source: str | Path | bytes, *, extraction_mode: str, user_id: str = "system",
    source_doc_id: str = "", expected_pages: int | None = None,
) -> dict[str, Any]:
    """Extract trial balance rows with Lumen. Prices use DATALAB_{FAST,BALANCED}_USD_PER_PAGE."""
    if _is_mock_mode():
        raise TableOCRError("Datalab extraction is disabled under mock")
    if extraction_mode not in _DATALAB_USD_PER_PAGE:
        raise TableOCRError("Datalab extraction_mode must be fast or balanced")
    if not isinstance(user_id, str) or not user_id.strip() or not isinstance(source_doc_id, str):
        raise TableOCRError("Datalab requires a non-empty user_id and a text source_doc_id")
    rate = _decimal_env(f"DATALAB_{extraction_mode.upper()}_USD_PER_PAGE") or _DATALAB_USD_PER_PAGE[extraction_mode]
    pdf_bytes = pdf_source if isinstance(pdf_source, bytes) else Path(pdf_source).read_bytes()
    schema = json.dumps(DATALAB_PAGE_SCHEMA, sort_keys=True, separators=(",", ":"))
    cached = _cache_path(pdf_bytes, "datalab", extraction_mode, schema=schema)

    def record(pages: int, *, cache_hit: bool = False, status: str = "success") -> None:
        record_external_ocr_usage(
            user_id=user_id, source_doc_id=source_doc_id or sha256(pdf_bytes).hexdigest(),
            model_name=f"datalab:{extraction_mode}", pages=pages, usd_cost_per_page=rate,
            cache_hit=cache_hit, status=status,
        )

    def checked(document: dict[str, Any]) -> dict[str, Any]:
        if not document["rows"]:
            if document.get("starts_with_brought_forward"):
                raise TableOCRError("Datalab returned no rows and reported Brought Forward")
            raise DatalabEmptyError("Datalab extraction_schema_json has no rows")
        return document

    if cached is not None and cached.is_file():
        try:
            entry = json.loads(cached.read_bytes())
            pages = entry["page_count"]
            document = _datalab_document(entry["extraction_schema_json"])
        except (OSError, ValueError, KeyError, TypeError, TableOCRError):
            pass  # A broken cache entry is a miss.
        else:
            if type(pages) is int and pages > 0 and expected_pages in (None, pages):
                record(pages, cache_hit=True, status="success" if document["rows"] else "failure")
                return checked(document)

    api_key = os.getenv("DATALAB_API_KEY", "").strip()
    if not api_key:
        raise TableOCRError("DATALAB_API_KEY is not set")
    _decimal_env("USD_TO_INR_RATE", required=True)
    pages = 0
    try:
        result = _request_datalab(pdf_bytes, extraction_mode=extraction_mode, schema=schema, api_key=api_key)
        count = result.get("page_count")
        if count is None:
            count = expected_pages
        if type(count) is not int or count < 1:
            raise TableOCRError("Datalab returned no valid page_count")
        pages = count
        if expected_pages is not None and pages != expected_pages:
            raise TableOCRError(f"Datalab processed {pages} pages, expected {expected_pages}")
        document = _datalab_document(result.get("extraction_schema_json"))
    except TableOCRError:
        # A completed job with unusable output still incurred its page charge.
        record(pages, status="failure")
        raise
    # A valid empty response is billable and repeatable. Cache it so auto
    # can reuse the fast attempt without buying the same read again.
    record(pages, status="success" if document["rows"] else "failure")
    if cached is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=cached.parent, delete_on_close=False) as tmp:
                tmp.write(json.dumps({"page_count": pages, "extraction_schema_json": document}).encode())
                tmp.close()
                Path(tmp.name).replace(cached)
        except OSError:
            pass
    return checked(document)
