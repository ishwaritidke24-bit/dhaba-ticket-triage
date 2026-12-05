"""FastAPI HTTP entrypoint exposing POST /triage and GET /health."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request, status

from app.config import Settings
from app.llm.provider import LLMProvider
from app.schemas import TicketIn, TriageResponse
from app.service import TicketInFlightError, TicketPayloadConflictError, TriageService


def create_app(
    settings: Settings | None = None,
    *,
    provider: LLMProvider | None = None,
) -> FastAPI:
    """Create and configure the Dhaba ticket triage FastAPI application."""
    resolved_settings = settings or Settings.from_env()
    triage_service = TriageService(resolved_settings, provider=provider)

    application = FastAPI(
        title="Dhaba Ticket Triage Service",
        version="0.1.0",
        description="Support ticket triage service with deterministic Money Gate and atomic idempotency.",
    )
    application.state.settings = resolved_settings
    application.state.triage_service = triage_service

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": resolved_settings.triage_mode}

    @application.post("/triage", response_model=TriageResponse)
    def triage_ticket(ticket: TicketIn, request: Request) -> TriageResponse:
        service: TriageService = request.app.state.triage_service
        try:
            return service.triage(ticket)
        except TicketInFlightError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
                headers={"Retry-After": "5"},
            ) from exc
        except TicketPayloadConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

    return application


app = create_app()
