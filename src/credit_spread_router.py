"""Stateless, offline credit spreading endpoints."""

from fastapi import APIRouter, HTTPException, Response

from src.books.cma import CMARequest, CreditSpread, spread, workbook_bytes

router = APIRouter(prefix="/api/credit/spread")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.post("")
def credit_spread(request: CMARequest) -> CreditSpread:
    try:
        return spread(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/excel", response_class=Response, responses={200: {"content": {XLSX: {}}}}
)
def credit_excel(request: CMARequest) -> Response:
    return Response(
        workbook_bytes(credit_spread(request)),
        media_type=XLSX,
        headers={"Content-Disposition": 'attachment; filename="cma.xlsx"'},
    )
