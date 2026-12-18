"""FastAPI entrypoint for SwingPilot V2.4 Pre-Trade Decision Cockpit."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from web_app.backend.routers.screener import router as screener_router
from web_app.backend.routers.setup import router as setup_router
from web_app.backend.routers.journal import router as journal_router
from web_app.backend.schemas import HealthResponse
from web_app.backend.services.symbol_master import SymbolMasterService

app = FastAPI(
    title="SwingPilot V2.4 Pre-Trade Decision Cockpit",
    version="2.4.0",
    description="Strictly Read-Only Pre-Entry Decision & Setup-Trigger Cockpit",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:4200", "http://127.0.0.1:4200"],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.include_router(screener_router)
app.include_router(setup_router)
app.include_router(journal_router)


@app.get("/api/health", response_model=HealthResponse)
def health() -> HealthResponse:
    from engines.common.feed_health import is_cross_process_rate_limited

    sym_master = SymbolMasterService()
    return HealthResponse(
        status="ok",
        mode="READ_ONLY",
        symbol_master_available=sym_master.is_available(),
        rate_limited=bool(is_cross_process_rate_limited()),
    )
