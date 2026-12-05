"""Run all 12 tickets from dhaba_tickets.json through POST /triage and print structured output."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def main() -> None:
    tickets_path = Path("dhaba_tickets.json")
    data = json.loads(tickets_path.read_text(encoding="utf-8"))
    tickets = data["tickets"]

    with tempfile.TemporaryDirectory() as tmpdir:
        base_settings = Settings.from_env()
        settings = Settings(
            triage_mode=base_settings.triage_mode,
            db_path=str(Path(tmpdir) / "run_12.db"),
            llm_api_key=base_settings.llm_api_key,
            llm_base_url=base_settings.llm_base_url,
            llm_model=base_settings.llm_model,
            llm_timeout_seconds=base_settings.llm_timeout_seconds,
            low_confidence_threshold=base_settings.low_confidence_threshold,
            allow_unused_monthly_auto_refund=base_settings.allow_unused_monthly_auto_refund,
        )
        app = create_app(settings)
        client = TestClient(app)

        results: list[dict] = []
        for ticket in tickets:
            resp = client.post("/triage", json=ticket)
            resp.raise_for_status()
            results.append(resp.json())

    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
