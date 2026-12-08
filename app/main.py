import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated

import anthropic
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from web3 import Web3

from app import assistant, auth, queries
from app.config import Settings, get_settings
from app.db import make_engine, make_session_factory
from app.metrics import render_database_metrics

log = logging.getLogger("stakelens.api")
WEB_DIR = Path(__file__).parent / "web"
MAX_BIGINT = 2**63 - 1


class ChallengeRequest(BaseModel):
    address: str

    @field_validator("address")
    @classmethod
    def checksum(cls, value: str) -> str:
        return _checksum(value)


class VerifyRequest(BaseModel):
    nonce: str = Field(max_length=32)
    signature: str = Field(max_length=200)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


class ShortCache:
    """Serves whole-table aggregates for a moment, since they only change when a block arrives.

    A burst of requests for one key runs the query once rather than once each: the first caller
    computes while the others wait for its result. Each key has its own lock, so a slow query for
    one key never holds up requests for another. The shared lock only guards the dictionaries and
    is never held while computing.
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, object]] = {}
        # One per key ever requested. The API's keys are a small fixed set (stats plus one per
        # allowed limit), so this stays bounded.
        self._key_locks: dict[str, threading.Lock] = {}

    def get(self, key: str, compute: Callable[[], object]) -> object:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and time.monotonic() < entry[0]:
                return entry[1]
            key_lock = self._key_locks.setdefault(key, threading.Lock())

        with key_lock:
            # Another caller may have filled the entry while this one waited for the key.
            with self._lock:
                entry = self._entries.get(key)
            if entry is not None and time.monotonic() < entry[0]:
                return entry[1]
            value = compute()
            with self._lock:
                self._entries[key] = (time.monotonic() + self._ttl, value)
            return value


def _checksum(value: str) -> str:
    if not Web3.is_address(value):
        raise ValueError("not a valid Ethereum address")
    return Web3.to_checksum_address(value)


def _path_wallet(address: str) -> str:
    try:
        return _checksum(address)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _cursor(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    try:
        block_number, log_index = queries.parse_event_cursor(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Both columns are BIGINT, so anything larger could only fail inside Postgres.
    if block_number > MAX_BIGINT or log_index > MAX_BIGINT:
        raise HTTPException(422, "cursor is out of range")
    return block_number, log_index


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
    anthropic_client: anthropic.Anthropic | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    engine = engine or make_engine(settings.database_url)
    sessions = make_session_factory(engine)
    if anthropic_client is None and settings.anthropic_api_key:
        anthropic_client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key, timeout=settings.assistant_timeout_seconds
        )

    app = FastAPI(title="stakelens", version="0.1.0")
    cache = ShortCache(settings.aggregate_cache_seconds)

    def db() -> Iterator[Session]:
        with sessions.begin() as session:
            yield session

    Db = Annotated[Session, Depends(db)]

    def signed_in_wallet(authorization: Annotated[str | None, Header()] = None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        wallet = None
        if scheme.lower() == "bearer":
            # Its own short session: a request-scoped one would keep its connection checked out
            # until the response is sent, including through the assistant's model calls.
            with sessions() as session:
                wallet = auth.wallet_for_token(session, token)
        if wallet is None:
            raise HTTPException(401, "sign in required")
        return wallet

    Wallet = Annotated[str, Depends(signed_in_wallet)]
    Limit = Annotated[int, Query(ge=1, le=200)]
    Before = Annotated[
        str | None,
        Query(
            max_length=40,
            description="An event's `cursor`. Returns the events before it, for the next page.",
        ),
    ]

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/health")
    def health(session: Db) -> dict:
        return {"status": "ok", **queries.sync_position(session)}

    @app.get("/metrics", include_in_schema=False)
    def metrics(session: Db) -> Response:
        return Response(render_database_metrics(session), media_type="text/plain; version=0.0.4")

    @app.get("/vault/reconciliation")
    def vault_reconciliation(session: Db) -> dict | None:
        return queries.latest_reconciliation(session)

    @app.get("/vault/stats")
    def vault_stats(session: Db) -> dict:
        return cache.get("stats", lambda: queries.vault_stats(session, settings.confirmations))

    @app.get("/vault/events")
    def vault_events(session: Db, limit: Limit = 50, before: Before = None) -> list[dict]:
        return queries.recent_events(session, settings.confirmations, limit, before=_cursor(before))

    @app.get("/vault/stakers")
    def vault_stakers(session: Db, limit: Limit = 10) -> list[dict]:
        return cache.get(f"stakers:{limit}", lambda: queries.top_stakers(session, limit))

    @app.get("/vault/reorgs")
    def vault_reorgs(session: Db, limit: Limit = 10) -> list[dict]:
        return queries.recent_reorgs(session, limit)

    @app.get("/wallets/{address}/position")
    def wallet_position(address: str, session: Db) -> dict:
        return queries.wallet_position(session, _path_wallet(address), settings.confirmations)

    @app.get("/wallets/{address}/events")
    def wallet_events(
        address: str, session: Db, limit: Limit = 50, before: Before = None
    ) -> list[dict]:
        return queries.recent_events(
            session,
            settings.confirmations,
            limit,
            wallet=_path_wallet(address),
            before=_cursor(before),
        )

    @app.post("/auth/challenge")
    def auth_challenge(body: ChallengeRequest, session: Db) -> dict:
        challenge = auth.create_challenge(session, settings, body.address)
        return {"nonce": challenge.nonce, "message": challenge.message}

    @app.post("/auth/verify")
    def auth_verify(body: VerifyRequest) -> dict:
        # Own transaction: a bad signature must still burn the nonce, so it commits before the
        # error reaches the client rather than rolling back with the request.
        with sessions.begin() as session:
            try:
                token, wallet, expires_at = auth.verify_challenge(
                    session, settings, body.nonce, body.signature
                )
            except auth.AuthError as exc:
                failure = str(exc)
            else:
                return {"token": token, "wallet": wallet, "expires_at": expires_at.isoformat()}
        raise HTTPException(401, failure)

    @app.get("/me/position")
    def my_position(wallet: Wallet, session: Db) -> dict:
        return queries.wallet_position(session, wallet, settings.confirmations)

    @app.post("/assistant/ask")
    def assistant_ask(body: AskRequest, wallet: Wallet) -> dict:
        if anthropic_client is None:
            raise HTTPException(503, "assistant is not configured: ANTHROPIC_API_KEY is not set")
        # The reservation and the usage record get their own transactions: the reservation must
        # be visible to concurrent requests before the model is called, and the usage must be
        # kept even when the request itself fails.
        with sessions.begin() as booking:
            call_id = assistant.reserve_call(
                booking, wallet, settings.assistant_model, settings.assistant_hourly_limit
            )
        if call_id is None:
            raise HTTPException(429, "hourly question limit reached for this wallet")

        answer = assistant.Answer(text="")
        outcome = "failed"
        try:
            assistant.ask(
                anthropic_client,
                settings.assistant_model,
                sessions,
                settings.confirmations,
                wallet,
                body.question,
                answer,
            )
            outcome = "answered"
        except anthropic.RateLimitError as exc:
            raise HTTPException(503, "the model is rate limited, try again shortly") from exc
        except anthropic.APITimeoutError as exc:
            raise HTTPException(504, "the model took too long to answer") from exc
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
            log.warning("anthropic call failed: %s", exc)
            raise HTTPException(502, "the model could not be reached") from exc
        except assistant.AssistantError as exc:
            raise HTTPException(502, str(exc)) from exc
        finally:
            with sessions.begin() as booking:
                assistant.finish_call(booking, call_id, answer, outcome)
        return {"answer": answer.text, "tools_used": answer.tools_used}

    return app


app = create_app()
