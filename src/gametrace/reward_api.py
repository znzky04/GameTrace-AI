"""Loopback-only HTTP target for controlled InnoDB reward tests.

The caller owns the test clock, build and fault switches. Never expose this
fixture to gameplay clients. Each scenario gets fresh synthetic player IDs.
"""

import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from threading import Barrier, BrokenBarrierError, Lock
from time import perf_counter, sleep
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, Engine, create_engine, make_url, text
from sqlalchemy.exc import IntegrityError

_LOCAL = {"127.0.0.1", "::1", "localhost"}
_ZONE = timezone(timedelta(hours=8))
_ID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
_PLAYER = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
_TABLES = (
    """players (
        player_id VARCHAR(64) PRIMARY KEY
    )""",
    """wallets (
        player_id VARCHAR(64) PRIMARY KEY,
        balance BIGINT NOT NULL,
        FOREIGN KEY (player_id) REFERENCES players(player_id)
    )""",
    """activities (
        activity_id VARCHAR(128) PRIMARY KEY,
        amount INT NOT NULL, starts_on DATE NOT NULL, ends_on DATE NOT NULL
    )""",
    """reward_claims (
        claim_id BIGINT AUTO_INCREMENT PRIMARY KEY,
        player_id VARCHAR(64) NOT NULL, activity_id VARCHAR(128) NOT NULL,
        game_day DATE NOT NULL, request_id VARCHAR(128) NOT NULL,
        build ENUM('normal','bad','fixed') NOT NULL,
        guard_key TINYINT GENERATED ALWAYS AS (IF(build = 'bad', NULL, 1)) STORED,
        UNIQUE KEY one_entitlement (player_id, activity_id, game_day, guard_key),
        FOREIGN KEY (player_id) REFERENCES players(player_id),
        FOREIGN KEY (activity_id) REFERENCES activities(activity_id)
    )""",
    """wallet_ledger (
        entry_id CHAR(32) PRIMARY KEY,
        claim_id BIGINT NOT NULL UNIQUE,
        player_id VARCHAR(64) NOT NULL, activity_id VARCHAR(128) NOT NULL,
        game_day DATE NOT NULL, request_id VARCHAR(128) NOT NULL, amount INT NOT NULL,
        INDEX by_entitlement (player_id, activity_id, game_day),
        FOREIGN KEY (claim_id) REFERENCES reward_claims(claim_id)
    )""",
)


class Player(BaseModel):
    model_config = ConfigDict(extra="forbid")
    player_id: _PLAYER


class Claim(Player):
    activity_id: _ID = "daily_login"
    request_id: _ID
    at: AwareDatetime
    build: Literal["normal", "bad", "fixed"] = "fixed"
    fault: Literal["none", "rollback", "delay", "race", "wrong_amount"] = "none"
    race_id: _ID | None = None

    @model_validator(mode="after")
    def paired_race(self):
        if self.at.year in (1, 9999):
            raise ValueError("Clock outside convertible range")
        if (self.fault == "race") != (self.race_id is not None):
            raise ValueError("Only a paired race requires race_id")
        return self


def game_day(at: datetime) -> date:
    """The test server changes activity day at 04:00 UTC+8."""
    return (at.astimezone(_ZONE) - timedelta(hours=4)).date()


def reward_engine(dsn: str) -> Engine:
    url = make_url(dsn)
    if (
        url.drivername != "mysql+pymysql"
        or url.host not in _LOCAL
        or not re.fullmatch(r"gametrace_[a-zA-Z0-9_]+", url.database or "")
        or url.query not in ({}, {"charset": "utf8mb4"})
    ):
        raise ValueError("Use a dedicated local mysql+pymysql database named gametrace_*")
    return create_engine(
        url,
        pool_size=8,
        max_overflow=16,
        pool_timeout=8,
        hide_parameters=True,
        connect_args={"connect_timeout": 5, "read_timeout": 15, "write_timeout": 10},
    )


def _setup(engine: Engine) -> None:
    with engine.begin() as db:
        for ddl in _TABLES:
            db.exec_driver_sql(
                f"CREATE TABLE IF NOT EXISTS {ddl} ENGINE=InnoDB "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
            )
        db.exec_driver_sql(
            "INSERT INTO activities(activity_id, amount, starts_on, ends_on) "
            "VALUES ('daily_login', 100, '2026-12-01', '2027-01-01') "
            "ON DUPLICATE KEY UPDATE activity_id = activity_id"
        )


class _Races:
    """Hold two distinct DB transactions just after their non-locking reads."""

    def __init__(self):
        self.lock = Lock()
        self.waiting: dict[tuple, Barrier] = {}

    def pair(self, key: tuple):
        with self.lock:
            barrier = self.waiting.pop(key, None)
            if barrier is None:
                barrier = self.waiting[key] = Barrier(2)
        try:
            barrier.wait(timeout=5)
        except BrokenBarrierError as error:
            with self.lock:
                if self.waiting.get(key) is barrier:
                    del self.waiting[key]
            raise HTTPException(503, "Missing race partner") from error


def _wallet(db: Connection, player_id: str):
    row = (
        db.execute(
            text("SELECT player_id, balance FROM wallets WHERE player_id=:p"), {"p": player_id}
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Unknown player")
    return dict(row)


def _activity(db: Connection, activity_id: str):
    row = (
        db.execute(text("SELECT * FROM activities WHERE activity_id=:a"), {"a": activity_id})
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Unknown activity")
    return dict(row)


def _post(engine: Engine, claim: Claim, day: date, races: _Races, trace: dict) -> dict:
    params = {
        "p": claim.player_id,
        "a": claim.activity_id,
        "day": day,
        "request": claim.request_id,
        "build": claim.build,
    }
    prior = text(
        "SELECT entry_id FROM wallet_ledger WHERE player_id=:p AND activity_id=:a "
        "AND game_day=:day ORDER BY claim_id LIMIT 1"
    )
    try:
        with engine.begin() as db:
            wallet = _wallet(db, claim.player_id)
            activity = _activity(db, claim.activity_id)
            if not activity["starts_on"] <= day < activity["ends_on"]:
                raise HTTPException(409, "Inactive activity")
            existing = db.scalar(prior, params)
            if claim.fault == "race":
                trace.update(
                    connection_id=db.scalar(text("SELECT CONNECTION_ID()")),
                    prior_seen=bool(existing),
                )
                races.pair((claim.player_id, claim.activity_id, day, claim.build, claim.race_id))
            if existing and claim.build != "bad":
                trace["decision"] = "prior_read"
                return dict(status="already_granted", entry_id=existing, amount=0, **wallet)

            # MySQL permits multiple NULL keys in a unique index. Only the seeded
            # bad build bypasses both the early return and the database guard.
            claim_id = db.execute(
                text(
                    "INSERT INTO reward_claims(player_id,activity_id,game_day,request_id,build) "
                    "VALUES (:p,:a,:day,:request,:build)"
                ),
                params,
            ).lastrowid
            # A single posting can also be incorrect. Keep the activity spec intact.
            amount = (
                150
                if claim.build == "bad" and claim.fault == "wrong_amount"
                else activity["amount"]
            )
            params.update(amount=amount, claim_id=claim_id, entry=uuid4().hex)
            db.execute(
                text("UPDATE wallets SET balance=balance+:amount WHERE player_id=:p"), params
            )
            if claim.fault == "rollback":
                # Read our own uncommitted writes before the exception aborts both.
                snapshot = (
                    db.execute(
                        text(
                            "SELECT w.balance AS balance_before_rollback, "
                            "c.claim_id AS claim_id_before_rollback, "
                            "CONNECTION_ID() AS connection_id "
                            "FROM wallets w JOIN reward_claims c ON c.player_id=w.player_id "
                            "WHERE w.player_id=:p AND c.claim_id=:claim_id "
                            "AND c.request_id=:request"
                        ),
                        params,
                    )
                    .mappings()
                    .one()
                )
                trace.update(snapshot)
                raise HTTPException(503, "Injected rollback after wallet update")
            db.execute(
                text(
                    "INSERT INTO wallet_ledger "
                    "(entry_id,claim_id,player_id,activity_id,game_day,request_id,amount) "
                    "VALUES (:entry,:claim_id,:p,:a,:day,:request,:amount)"
                ),
                params,
            )
            granted = dict(
                status="granted",
                entry_id=params["entry"],
                amount=params["amount"],
                **_wallet(db, claim.player_id),
            )
        trace["decision"] = "posted"
        return granted
    except IntegrityError as error:
        if error.orig.args[0] != 1062 or "one_entitlement" not in str(error.orig):
            raise
        # The losing transaction has rolled back. A fresh read sees the winner.
        with engine.connect() as db:
            entry = db.execute(prior, params).scalar_one()
            trace["decision"] = "unique_conflict"
            return dict(
                status="already_granted", entry_id=entry, amount=0, **_wallet(db, claim.player_id)
            )


def create_reward_app(dsn: str) -> FastAPI:
    engine = reward_engine(dsn)
    races = _Races()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            _setup(engine)
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="GameTrace local reward fixture", lifespan=lifespan)
    app.state.engine = engine
    app.state.events = []
    app.state.dropped_events = 0
    event_lock = Lock()

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if not request.client or request.client.host not in _LOCAL | {"testclient"}:
            return JSONResponse({"detail": "Local tests only"}, status_code=403)
        return await call_next(request)

    @app.post("/players", status_code=201)
    def register(player: Player):
        try:
            with engine.begin() as db:
                params = {"p": player.player_id}
                db.execute(text("INSERT INTO players(player_id) VALUES (:p)"), params)
                db.execute(text("INSERT INTO wallets(player_id,balance) VALUES (:p,1000)"), params)
        except IntegrityError as error:
            if error.orig.args[0] != 1062:
                raise
            raise HTTPException(409, "Player already registered") from error
        return {"player_id": player.player_id, "balance": 1000}

    @app.get("/players/{player_id}")
    @app.get("/players/{player_id}/wallet")
    def wallet(player_id: _PLAYER):
        with engine.connect() as db:
            return _wallet(db, player_id)

    @app.get("/activities/{activity_id}")
    def activity(activity_id: _ID):
        with engine.connect() as db:
            return _activity(db, activity_id)

    def history(player_id: str, table: str):
        with engine.connect() as db:
            _wallet(db, player_id)
            rows = db.execute(
                text(f"SELECT * FROM {table} WHERE player_id=:p ORDER BY claim_id"),
                {"p": player_id},
            )
            return [dict(row) for row in rows.mappings()]

    @app.get("/players/{player_id}/claims")
    def claims(player_id: _PLAYER):
        return history(player_id, "reward_claims")

    @app.get("/players/{player_id}/ledger")
    def ledger(player_id: _PLAYER):
        return history(player_id, "wallet_ledger")

    @app.post("/rewards/claim")
    def claim_reward(claim: Claim):
        start = perf_counter()
        day = game_day(claim.at)
        code = 500
        event_type = "reward_error"
        attrs = {"quest_id": claim.activity_id, "claim_instance_id": day.isoformat()}
        try:
            result = _post(engine, claim, day, races, attrs)
            code = 200
            attrs.update(entry_id=result["entry_id"], amount=result["amount"])
            event_type = f"reward_{result['status']}"
        except HTTPException as error:
            code = error.status_code
            event_type = "reward_rejected"
            attrs["reason"] = error.detail
            raise
        finally:
            event = dict(
                event_id=uuid4().hex,
                timestamp=claim.at.isoformat(),
                player_hash=claim.player_id,
                request_id=claim.request_id,
                release_version=claim.build,
                service="rewards",
                event_type=event_type,
                severity="info" if code == 200 else "error",
                status_code=code,
                latency_ms=int((perf_counter() - start) * 1000),
                attributes=attrs,
            )
            with event_lock:
                if len(app.state.events) < 50_000:
                    app.state.events.append(event)
                else:
                    app.state.dropped_events += 1
        if claim.fault == "delay":
            sleep(1)  # Released DB connection, committed state, HTTP response still pending.
        return {**result, "game_day": day.isoformat()}

    return app
