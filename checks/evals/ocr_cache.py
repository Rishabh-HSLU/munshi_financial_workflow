# checks/evals/ocr_cache.py
"""SHA-256 Stage-1 OCR and geometry cache for evaluation runs.

Persists Stage-1 OCR results (rendered page size, stamp pixel count, and
Tesseract TSV) and Stage-1 DocumentGeometry under ``reports/ocr_cache/`` so
repeated evaluation runs complete in seconds without modifying ``src/``.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Iterator
from unittest.mock import patch
import uuid

from PIL import Image

from src.ingest import stage1_geometry

DEFAULT_OCR_CACHE_DIR = Path(__file__).resolve().parents[2] / "reports" / "ocr_cache"
_CLEANED_NAME_RE = re.compile(r"cleaned-(\d+)\.png$")


def resolve_ocr_cache_dir(cache_dir: str | Path | None = None) -> Path:
    """Resolve the Stage-1 OCR cache directory under reports/ocr_cache/."""
    if cache_dir is not None:
        return Path(cache_dir)
    env_val = os.getenv("EVAL_OCR_CACHE_DIR", "").strip()
    return Path(env_val) if env_val else DEFAULT_OCR_CACHE_DIR


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _serialize_geometry(geom: stage1_geometry.DocumentGeometry) -> dict[str, Any]:
    pages_data: list[dict[str, Any]] = []
    for page in geom.pages:
        token_index: dict[int, int] = {}
        tokens_list: list[dict[str, Any]] = []
        for idx, tok in enumerate(page.tokens):
            if tok.raw_value is not None:
                raise ValueError("Cannot JSON-serialize non-None raw_value in DocumentGeometry cache")
            token_index[id(tok)] = idx
            tokens_list.append(asdict(tok))

        rows_data: list[dict[str, Any]] = []
        for row in page.rows:
            cells_data: list[dict[str, Any]] = []
            for cell in row.cells:
                if cell.raw_value is not None:
                    raise ValueError("Cannot JSON-serialize non-None cell raw_value")
                indices: list[int] = []
                all_indexed = True
                for tok in cell.tokens:
                    tok_idx = token_index.get(id(tok))
                    if tok_idx is None:
                        all_indexed = False
                        break
                    indices.append(tok_idx)
                cell_dict: dict[str, Any] = {
                    "text": cell.text,
                    "x0": cell.x0,
                    "y0": cell.y0,
                    "x1": cell.x1,
                    "y1": cell.y1,
                    "conf": cell.conf,
                    "is_bold": cell.is_bold,
                    "is_italic": cell.is_italic,
                    "font_role": cell.font_role,
                    "column_band": cell.column_band,
                }
                if all_indexed:
                    cell_dict["token_indices"] = indices
                else:
                    cell_dict["tokens"] = [asdict(t) for t in cell.tokens]
                cells_data.append(cell_dict)

            rows_data.append(
                {
                    "page_number": row.page_number,
                    "row_index": row.row_index,
                    "bbox": list(row.bbox),
                    "cells": cells_data,
                    "indent_x": row.indent_x,
                    "font_role": row.font_role,
                    "is_bold": row.is_bold,
                    "is_italic": row.is_italic,
                }
            )

        pages_data.append(
            {
                "page_number": page.page_number,
                "width": page.width,
                "height": page.height,
                "source_kind": page.source_kind,
                "dpi": page.dpi,
                "tokens": tokens_list,
                "rows": rows_data,
                "column_bands": [asdict(b) for b in page.column_bands],
                "sheet_name": page.sheet_name,
                "stamp_pixels_removed": page.stamp_pixels_removed,
            }
        )

    return {
        "version": 1,
        "file_format": geom.file_format,
        "pages": pages_data,
    }


def _deserialize_geometry(payload: dict[str, Any], source_path: Path) -> stage1_geometry.DocumentGeometry:
    if payload.get("version") != 1:
        raise ValueError("Unsupported geometry cache version")

    pages: list[stage1_geometry.PageGeometry] = []
    for p_data in payload["pages"]:
        tokens = tuple(stage1_geometry.GeoToken(**t) for t in p_data["tokens"])
        rows: list[stage1_geometry.GeoRow] = []
        for r_data in p_data["rows"]:
            cells: list[stage1_geometry.GeoCell] = []
            for c_data in r_data["cells"]:
                if "token_indices" in c_data:
                    cell_tokens = tuple(tokens[i] for i in c_data["token_indices"])
                else:
                    cell_tokens = tuple(stage1_geometry.GeoToken(**t) for t in c_data.get("tokens", ()))
                cells.append(
                    stage1_geometry.GeoCell(
                        text=c_data["text"],
                        x0=c_data["x0"],
                        y0=c_data["y0"],
                        x1=c_data["x1"],
                        y1=c_data["y1"],
                        conf=c_data["conf"],
                        is_bold=c_data["is_bold"],
                        is_italic=c_data["is_italic"],
                        font_role=c_data["font_role"],
                        column_band=c_data["column_band"],
                        tokens=cell_tokens,
                    )
                )
            bbox_raw = r_data["bbox"]
            rows.append(
                stage1_geometry.GeoRow(
                    page_number=r_data["page_number"],
                    row_index=r_data["row_index"],
                    bbox=(float(bbox_raw[0]), float(bbox_raw[1]), float(bbox_raw[2]), float(bbox_raw[3])),
                    cells=tuple(cells),
                    indent_x=r_data["indent_x"],
                    font_role=r_data["font_role"],
                    is_bold=r_data["is_bold"],
                    is_italic=r_data["is_italic"],
                )
            )
        bands = tuple(stage1_geometry.ColumnBand(**b) for b in p_data["column_bands"])
        pages.append(
            stage1_geometry.PageGeometry(
                page_number=p_data["page_number"],
                width=p_data["width"],
                height=p_data["height"],
                source_kind=p_data["source_kind"],
                dpi=p_data["dpi"],
                tokens=tokens,
                rows=tuple(rows),
                column_bands=bands,
                sheet_name=p_data.get("sheet_name"),
                stamp_pixels_removed=p_data.get("stamp_pixels_removed", 0),
            )
        )

    return stage1_geometry.DocumentGeometry(
        pages=tuple(pages),
        source_path=str(source_path),
        file_format=str(payload.get("file_format") or "pdf"),
    )


class _CachedRawImage:
    """Lightweight stand-in for a rendered scanned page on OCR cache hit."""

    def __init__(self, page_number: int, width: int, height: int) -> None:
        self.page_number = page_number
        self.size = (width, height)

    def __enter__(self) -> _CachedRawImage:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _CachedCleanedImage:
    """Lightweight stand-in for a stamp-cleaned page on OCR cache hit."""

    def __init__(self, page_number: int, size: tuple[int, int]) -> None:
        self.page_number = page_number
        self.size = size

    def save(self, fp: str | Path, *_args: object, **_kwargs: object) -> None:
        Path(fp).write_bytes(b"")


class _ModuleAttrProxy:
    """Proxy selected module attributes without mutating the underlying module."""

    def __init__(self, target: Any, **overrides: Any) -> None:
        self._target = target
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._target, name)


@contextmanager
def use_stage1_ocr_cache(cache_dir: str | Path | None = None, *, enabled: bool = True) -> Iterator[None]:
    """Context manager enabling SHA-256 Stage-1 OCR + geometry caching for PDFs."""
    if not enabled:
        yield
        return

    cache_root = resolve_ocr_cache_dir(cache_dir)
    ocr_dir = cache_root / "ocr"
    geom_dir = cache_root / "geom"
    locks_dir = cache_root / "locks"
    for folder in (ocr_dir, geom_dir, locks_dir):
        folder.mkdir(parents=True, exist_ok=True)

    orig_extract_pdf = stage1_geometry.extract_pdf_geometry
    orig_render_png = stage1_geometry._render_scanned_page_png
    orig_remove_stamps = stage1_geometry.remove_color_ink_stamps
    orig_image_open = Image.open
    orig_subprocess_run = subprocess.run

    stage1_src_path = Path(stage1_geometry.__file__)
    stage1_hash = hashlib.sha256(stage1_src_path.read_bytes()).hexdigest()[:16]
    stamp_hash = hashlib.sha256(inspect.getsource(orig_remove_stamps).encode("utf-8")).hexdigest()[:16]

    def _run_with_page_ocr_cache(pdf_path: Path, pdf_sha256: str, dpi: int) -> stage1_geometry.DocumentGeometry:
        hit_markers: dict[Path, tuple[int, dict[str, Any]]] = {}
        hit_pages: dict[int, dict[str, Any]] = {}
        active_page_meta: dict[int, tuple[int, int, int]] = {}
        pending_page_num: list[int] = []

        def _ocr_path(page_number: int) -> Path:
            return ocr_dir / f"{pdf_sha256}_p{page_number}_dpi{dpi}_{stamp_hash}.json"

        def cached_render_png(p_path: Path, page_number: int, p_dpi: int, directory: Path) -> Path:
            entry_path = _ocr_path(page_number)
            if entry_path.is_file():
                try:
                    entry = json.loads(entry_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(entry, dict)
                        and isinstance(entry.get("width"), int)
                        and isinstance(entry.get("height"), int)
                        and isinstance(entry.get("stamp_pixels_removed"), int)
                        and isinstance(entry.get("tsv"), str)
                    ):
                        marker = directory / f"ocr-hit-{page_number}.png"
                        marker.write_bytes(b"")
                        hit_markers[marker.resolve()] = (page_number, entry)
                        hit_pages[page_number] = entry
                        return marker
                except (OSError, ValueError, TypeError):
                    pass
            pending_page_num[:] = [page_number]
            return orig_render_png(p_path, page_number, p_dpi, directory)

        def cached_image_open(fp: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(fp, (str, Path)):
                resolved = Path(fp).resolve()
                if resolved in hit_markers:
                    page_number, entry = hit_markers[resolved]
                    return _CachedRawImage(page_number, entry["width"], entry["height"])
            return orig_image_open(fp, *args, **kwargs)

        def cached_remove_stamps(image: Any) -> tuple[Any, int]:
            if isinstance(image, _CachedRawImage):
                entry = hit_pages[image.page_number]
                return _CachedCleanedImage(image.page_number, image.size), int(entry["stamp_pixels_removed"])
            cleaned, removed = orig_remove_stamps(image)
            if pending_page_num:
                w, h = cleaned.size
                active_page_meta[pending_page_num[-1]] = (int(w), int(h), int(removed))
            return cleaned, removed

        def cached_subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            if (
                isinstance(cmd, (list, tuple))
                and len(cmd) >= 5
                and "tesseract" in Path(str(cmd[0])).name.lower()
                and "tsv" in cmd
            ):
                match = _CLEANED_NAME_RE.search(Path(str(cmd[1])).name)
                if match:
                    page_number = int(match.group(1))
                    if page_number in hit_pages:
                        return subprocess.CompletedProcess(cmd, 0, stdout=hit_pages[page_number]["tsv"], stderr="")
                    proc = orig_subprocess_run(cmd, *args, **kwargs)
                    meta = active_page_meta.get(page_number)
                    if proc.returncode == 0 and isinstance(proc.stdout, str) and meta is not None:
                        w, h, removed = meta
                        _atomic_write_json(
                            _ocr_path(page_number),
                            {
                                "width": w,
                                "height": h,
                                "stamp_pixels_removed": removed,
                                "tsv": proc.stdout,
                            },
                        )
                    return proc
            return orig_subprocess_run(cmd, *args, **kwargs)

        with ExitStack() as inner_stack:
            inner_stack.enter_context(patch.object(stage1_geometry, "_render_scanned_page_png", cached_render_png))
            inner_stack.enter_context(patch.object(stage1_geometry, "remove_color_ink_stamps", cached_remove_stamps))
            inner_stack.enter_context(patch.object(stage1_geometry, "Image", _ModuleAttrProxy(Image, open=cached_image_open)))
            inner_stack.enter_context(
                patch.object(stage1_geometry, "subprocess", _ModuleAttrProxy(subprocess, run=cached_subprocess_run))
            )
            return orig_extract_pdf(pdf_path, dpi=dpi)

    def cached_extract_pdf_geometry(
        path: str | Path,
        *,
        dpi: int = stage1_geometry.DEFAULT_SCANNED_DPI,
    ) -> stage1_geometry.DocumentGeometry:
        pdf_path = Path(path)
        if not pdf_path.is_file():
            raise FileNotFoundError(pdf_path)
        pdf_sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        geom_path = geom_dir / f"{pdf_sha256}_dpi{dpi}_{stage1_hash}.json"

        def _try_load_geom() -> stage1_geometry.DocumentGeometry | None:
            if not geom_path.is_file():
                return None
            try:
                payload = json.loads(geom_path.read_text(encoding="utf-8"))
                return _deserialize_geometry(payload, pdf_path)
            except (OSError, ValueError, TypeError, KeyError):
                return None

        cached_geom = _try_load_geom()
        if cached_geom is not None:
            return cached_geom

        lock_path = locks_dir / f"{pdf_sha256}_dpi{dpi}.lock"
        with lock_path.open("w", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                cached_geom = _try_load_geom()
                if cached_geom is not None:
                    return cached_geom
                geometry = _run_with_page_ocr_cache(pdf_path, pdf_sha256, dpi)
                try:
                    _atomic_write_json(geom_path, _serialize_geometry(geometry))
                except (OSError, ValueError, TypeError):
                    pass
                return geometry
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    with patch.object(stage1_geometry, "extract_pdf_geometry", cached_extract_pdf_geometry):
        yield
