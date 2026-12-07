"""The worker's HTTP application: every router mounted under /api."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

from worker.api import reports

app = FastAPI()
api = APIRouter(prefix="/api")


@api.get("/health")
def health() -> dict[str, str]:
    """Answer while the worker is up."""
    return {"status": "ok"}


api.include_router(reports.router)
app.include_router(api)
