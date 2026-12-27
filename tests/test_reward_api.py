"""Use an explicitly isolated MySQL DSN for the integration section."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text

from gametrace.reward_api import Claim, create_reward_app, game_day, reward_engine
from gametrace.reward_load import _validate
from gametrace.schemas import GameEvent

NOW = "2026-12-22T04:00:00+08:00"


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ("2026-12-22T03:59:59+08:00", "2026-12-21"),
        (NOW, "2026-12-22"),
        ("2026-12-21T20:00:00+00:00", "2026-12-22"),
    ],
)
def test_server_reset(clock, expected):
    assert game_day(datetime.fromisoformat(clock)).isoformat() == expected


@pytest.mark.parametrize(
    "change",
    [
        {"at": "2026-12-22T06:30:00"},
        {"amount": 700},
        {"fault": "race"},
        {"race_id": "unused"},
        {"build": "typo"},
        {"request_id": ""},
    ],
)
def test_claim_contract(change):
    with pytest.raises(ValidationError):
        Claim.model_validate({"player_id": "player-001", "request_id": "req", "at": NOW, **change})


@pytest.mark.parametrize(
    "dsn",
    [
        "sqlite://",
        "mysql+pymysql://127.0.0.1/production",
        "mysql+pymysql://example.org/gametrace_test",
        "mysql+pymysql://localhost/gametrace_test?host=example.org",
    ],
)
def test_only_dedicated_loopback_database(dsn):
    with pytest.raises(ValueError, match="dedicated local"):
        reward_engine(dsn)


def test_bursts_validate_every_job_before_starting():
    url = "http://127.0.0.1:18276"
    job = {"build": "fixed", "mode": "hot", "users": 100, "players": ["player-001"]}
    assert _validate({"url": url, "jobs": [job]}) == (url, [job])
    for change in ({"mode": "individual"}, {"users": 101}, {"users": True}, {"users": -1}):
        with pytest.raises(ValueError):
            _validate({"url": url, "jobs": [job, {**job, **change}]})
    with pytest.raises(ValueError):
        _validate({"url": url, "jobs": [job] * 17})
    for address in ("http://example.org:8080", url + "@example.org", url + "/path"):
        with pytest.raises(ValueError):
            _validate({"url": address, "jobs": [job]})


@pytest.fixture
def target():
    dsn = os.environ.get("GAMETRACE_TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("Set GAMETRACE_TEST_MYSQL_DSN to run local InnoDB integration tests")
    player = "qa-" + uuid4().hex
    app = create_reward_app(dsn)
    with TestClient(app) as client:
        response = client.post("/players", json={"player_id": player})
        assert response.status_code == 201
        assert response.json()["balance"] == 1000
        yield client, app, {"player_id": player, "request_id": "first", "at": NOW}


def test_mysql_rollback_and_game_day(target):
    client, app, request = target
    path = "/players/" + request["player_id"]
    assert client.get(path).json()["balance"] == 1000
    assert client.get("/activities/daily_login").json()["amount"] == 100
    assert client.post("/players", json={"player_id": request["player_id"]}).status_code == 409
    for changes, status in (
        ({"player_id": "missing-" + uuid4().hex}, 404),
        ({"activity_id": "missing"}, 404),
        ({"at": "2027-01-01T04:00:00+08:00"}, 409),
        ({"fault": "rollback"}, 503),
    ):
        result = client.post("/rewards/claim", json={**request, **changes})
        assert result.status_code == status
    assert client.get(path + "/claims").json() == []
    assert client.get(path + "/ledger").json() == []
    assert client.get(path + "/wallet").json()["balance"] == 1000
    first = client.post("/rewards/claim", json=request).json()
    for request_id in ("first", "retry"):
        retry = client.post("/rewards/claim", json={**request, "request_id": request_id}).json()
        assert retry["status"] == "already_granted"
        assert retry["entry_id"] == first["entry_id"]
        assert retry["amount"] == 0 and retry["balance"] == 1100
    tomorrow = {**request, "at": "2026-12-23T04:00:00+08:00", "request_id": "tomorrow"}
    assert client.post("/rewards/claim", json=tomorrow).json()["balance"] == 1200
    assert [e["game_day"] for e in client.get(path + "/ledger").json()] == [
        "2026-12-22",
        "2026-12-23",
    ]
    events = [GameEvent.model_validate(e) for e in app.state.events]
    assert len(events) == len({e.event_id for e in events}) == 8
    assert sum(e.event_type == "reward_granted" for e in events) == 2


@pytest.mark.parametrize("build", ["normal", "bad", "fixed"])
def test_mysql_rollback_observed_before_and_after_abort(target, build):
    client, app, request = target
    response = client.post("/rewards/claim", json={**request, "build": build, "fault": "rollback"})
    assert response.status_code == 503
    (event,) = app.state.events
    assert event["event_type"] == "reward_rejected"
    attrs = event["attributes"]
    assert attrs["balance_before_rollback"] == 1100
    for key in ("claim_id_before_rollback", "connection_id"):
        assert type(attrs[key]) is int and attrs[key] > 0

    observer = reward_engine(os.environ["GAMETRACE_TEST_MYSQL_DSN"])
    try:
        with observer.connect() as db:
            assert db.scalar(text("SELECT CONNECTION_ID()")) != attrs["connection_id"]
            params = {"p": request["player_id"], "c": attrs["claim_id_before_rollback"]}
            assert db.scalar(text("SELECT balance FROM wallets WHERE player_id=:p"), params) == 1000
            assert (
                db.scalar(
                    text("SELECT COUNT(*) FROM reward_claims WHERE player_id=:p OR claim_id=:c"),
                    params,
                )
                == 0
            )
            assert (
                db.scalar(
                    text("SELECT COUNT(*) FROM wallet_ledger WHERE player_id=:p OR claim_id=:c"),
                    params,
                )
                == 0
            )
    finally:
        observer.dispose()


@pytest.mark.parametrize(("build", "credited"), [("normal", 100), ("bad", 150), ("fixed", 100)])
def test_mysql_single_posting_amount(target, build, credited):
    client, app, request = target
    response = client.post(
        "/rewards/claim", json={**request, "build": build, "fault": "wrong_amount"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "granted" and body["amount"] == credited
    assert body["balance"] == 1000 + credited
    with app.state.engine.connect() as db:
        key = {"p": request["player_id"]}
        assert (
            db.scalar(text("SELECT amount FROM activities WHERE activity_id='daily_login'")) == 100
        )
        ledger = db.execute(
            text("SELECT entry_id, amount FROM wallet_ledger WHERE player_id=:p"), key
        ).one()
        assert ledger == (body["entry_id"], credited)
        assert (
            db.scalar(text("SELECT balance FROM wallets WHERE player_id=:p"), key)
            == 1000 + credited
        )
    (event,) = app.state.events
    assert event["event_type"] == "reward_granted"
    assert event["attributes"]["amount"] == credited
    assert event["attributes"]["entry_id"] == body["entry_id"]


@pytest.mark.parametrize(("build", "postings"), [("normal", 1), ("bad", 2), ("fixed", 1)])
def test_mysql_two_transactions_same_entitlement(target, build, postings):
    client, app, request = target
    pair = {**request, "build": build, "fault": "race", "race_id": "same-day"}

    def send(index):
        return client.post("/rewards/claim", json={**pair, "request_id": f"concurrent-{index}"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, [1, 2]))
    assert [r.status_code for r in responses] == [200, 200]
    assert sum(r.json()["status"] == "granted" for r in responses) == postings
    assert len({r.json()["entry_id"] for r in responses}) == postings
    trace = [event["attributes"] for event in app.state.events]
    assert len({item["connection_id"] for item in trace}) == 2
    assert all(item["prior_seen"] is False for item in trace)
    assert sorted(item["decision"] for item in trace) == [
        "posted",
        "posted" if build == "bad" else "unique_conflict",
    ]
    with app.state.engine.connect() as db:
        key = {"p": request["player_id"]}
        assert (
            db.scalar(text("SELECT COUNT(*) FROM reward_claims WHERE player_id=:p"), key)
            == postings
        )
        amount = db.scalar(text("SELECT SUM(amount) FROM wallet_ledger WHERE player_id=:p"), key)
        assert amount == postings * 100
        assert (
            db.scalar(text("SELECT balance FROM wallets WHERE player_id=:p"), key) == 1000 + amount
        )
