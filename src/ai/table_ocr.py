"""Pluggable Document Table-OCR client (LlamaParse v2 baseline) for messy/scanned PDFs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import time
import urllib.error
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


class TableOCRError(AIGatewayError):
    """Raised when an external Table-OCR backend fails or times out."""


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


def _cache_path(pdf_bytes: bytes, backend: str, tier: str) -> Path | None:
    if os.getenv("TABLE_OCR_CACHE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    cache_dir = Path(os.getenv("TABLE_OCR_CACHE_DIR", "reports/table_ocr_cache"))
    digest = sha256(pdf_bytes).hexdigest()[:24]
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
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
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
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TableOCRError(f"Table-OCR returned invalid JSON from {url}") from exc
    if not isinstance(payload, dict):
        raise TableOCRError(f"Table-OCR expected JSON object from {url}")
    return payload


def _encode_multipart(filename: str, pdf_bytes: bytes) -> tuple[bytes, str]:
    boundary = f"----MunshiTableOCR{uuid.uuid4().hex}"
    chunks = [
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="purpose"\r\n\r\nparse\r\n',
        f"--{boundary}\r\n".encode("ascii"),
        (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8"),
        pdf_bytes,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ]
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
