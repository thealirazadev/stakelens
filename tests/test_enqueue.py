"""Idempotency rules of the queue's front door. Needs Postgres only, no chain."""

import pytest
from sqlalchemy import func, select

from app.models import OutboundTx
from app.txqueue import IdempotencyConflict, enqueue
from app.txworker import transfer_calldata
from tests.fakes import ALICE, BOB

SENDER = "0x00000000000000000000000000000000000000aa"
TOKEN = "0x00000000000000000000000000000000000000cc"


def queue(sessions, key: str, amount: int, to: str = TOKEN, value: int = 0) -> OutboundTx:
    with sessions.begin() as session:
        return enqueue(session, key, SENDER, to, transfer_calldata(ALICE, amount), value)


def count(sessions) -> int:
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(OutboundTx))


def test_repeating_a_request_returns_the_original(sessions):
    first = queue(sessions, "topup-1", 1000)
    again = queue(sessions, "topup-1", 1000)

    assert again.id == first.id
    assert count(sessions) == 1


def test_address_and_calldata_case_do_not_count_as_a_change(sessions):
    first = queue(sessions, "topup-1", 1000)
    with sessions.begin() as session:
        again = enqueue(
            session,
            "topup-1",
            SENDER.upper().replace("0X", "0x"),
            TOKEN.lower(),
            transfer_calldata(ALICE, 1000).upper().replace("0X", "0x"),
        )

    assert again.id == first.id


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"amount": 2000}, "data"),
        ({"to": "0x00000000000000000000000000000000000000dd"}, "to_address"),
        ({"value": 1}, "value"),
    ],
)
def test_reusing_a_key_for_a_different_request_is_refused(sessions, change, field):
    queue(sessions, "topup-1", 1000)
    request = {"amount": 1000, **change}

    with pytest.raises(IdempotencyConflict, match=field):
        queue(sessions, "topup-1", **request)

    assert count(sessions) == 1


def test_a_different_sender_cannot_reuse_a_key(sessions):
    queue(sessions, "topup-1", 1000)

    with pytest.raises(IdempotencyConflict, match="sender"), sessions.begin() as session:
        enqueue(session, "topup-1", BOB, TOKEN, transfer_calldata(ALICE, 1000))
