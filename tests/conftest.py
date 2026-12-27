import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from gametrace.api import create_app
from gametrace.config import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        data_dir=tmp_path,
        llm_api_key=None,
        llm_base_url=None,
        llm_model=None,
    )


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def make_event(
    index: int,
    *,
    version: str = "1.1.0",
    service: str = "auth",
    event_type: str = "auth_succeeded",
    request_id: str | None = None,
    player_hash: str | None = None,
    status_code: int = 200,
    latency_ms: int = 20,
    attributes: dict | None = None,
) -> dict:
    return {
        "event_id": f"evt-{index}",
        "timestamp": (datetime(2026, 10, 3, tzinfo=UTC) + timedelta(seconds=index)).isoformat(),
        "request_id": request_id or f"req-{index}",
        "player_hash": player_hash or f"player-{index:04d}",
        "release_version": version,
        "service": service,
        "event_type": event_type,
        "severity": "error" if status_code >= 400 else "info",
        "latency_ms": latency_ms,
        "status_code": status_code,
        "attributes": attributes or {},
    }


def jsonl(*events: dict) -> bytes:
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode()
