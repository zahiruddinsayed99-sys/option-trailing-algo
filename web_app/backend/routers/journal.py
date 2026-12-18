"""Read-only EOD Archive & Trade Post-Mortem endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from web_app.backend.services.eod_journal import list_archive_dates, load_eod_report

router = APIRouter(prefix="/api/journal", tags=["journal"])


@router.get("/dates")
def get_journal_dates() -> dict[str, list[str]]:
    return {"dates": list_archive_dates()}


@router.get("/{date_str}")
def get_journal_report(date_str: str) -> dict:
    try:
        return load_eod_report(date_str)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
