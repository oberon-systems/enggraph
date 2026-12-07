"""HTTP routes serving the reports the worker builds."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter

from worker.reports.daily import DailyTotals, build_daily_report
from worker.reports.export import export_csv

ROWS: list[tuple[date, str, int]] = []

router = APIRouter(prefix="/reports")


@router.get("/daily/{day}")
def daily(day: date) -> DailyTotals:
    """Build and return the report of one day."""
    return build_daily_report(ROWS, day)


@router.post("/export")
def export(day: date) -> str:
    """Export the report of one day as CSV."""
    return export_csv([build_daily_report(ROWS, day)])
