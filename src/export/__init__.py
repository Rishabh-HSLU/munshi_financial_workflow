"""Deterministic statement exports."""

from dataclasses import dataclass
from typing import Literal

from src.engine.balance_sheet import CompiledBalanceSheet

from .presentation import Layout, RoundingWarning, Unit, prepare_statement
from .renderers import render_csv, render_pdf, render_xlsx

ExportFormat = Literal["xlsx", "csv", "pdf"]
RENDERERS = {
    "xlsx": (render_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "csv": (render_csv, "text/csv"),
    "pdf": (render_pdf, "application/pdf"),
}


@dataclass(frozen=True, slots=True)
class ExportResult:
    content: bytes
    media_type: str
    rounding_warnings: tuple[RoundingWarning, ...]


def export_statement(
    statement: CompiledBalanceSheet, file_format: ExportFormat, *,
    layout: Layout | None = None, unit: Unit | None = None, allow_draft: bool = False,
) -> ExportResult:
    if file_format not in RENDERERS:
        raise ValueError(f"Unsupported export format: {file_format}")
    presentation = prepare_statement(statement, layout=layout, unit=unit, allow_draft=allow_draft)
    render, media_type = RENDERERS[file_format]
    return ExportResult(render(presentation), media_type, presentation.rounding_warnings)
