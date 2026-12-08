"""Paging through event history with the `before` cursor."""

import pytest

from app.indexer import Indexer
from tests.fakes import ALICE, BOB, FakeChain

E18 = 10**18


def index_all(sessions, chain: FakeChain) -> None:
    while Indexer(sessions, chain).sync_once().blocks:
        pass


def all_pages(client, path: str, limit: int) -> list[list[dict]]:
    pages, params = [], {"limit": limit}
    while True:
        page = client.get(path, params=params).json()
        if not page:
            return pages
        pages.append(page)
        params = {"limit": limit, "before": page[-1]["cursor"]}


@pytest.fixture
def chain(sessions) -> FakeChain:
    """Twelve events over five blocks, several in the same block, so log indexes matter."""
    chain = FakeChain()
    chain.mine(("Staked", ALICE, 10 * E18), ("Staked", BOB, 5 * E18), ("Staked", ALICE, E18))
    chain.mine(("Unstaked", BOB, E18))
    chain.mine(("Staked", BOB, 2 * E18), ("RewardClaimed", ALICE, 3), ("Staked", ALICE, E18))
    chain.mine()
    chain.mine(
        ("Unstaked", ALICE, E18),
        ("Staked", BOB, E18),
        ("Staked", ALICE, E18),
        ("Staked", BOB, E18),
        ("Unstaked", ALICE, E18),
    )
    index_all(sessions, chain)
    return chain


def test_pages_cover_the_whole_history_once_in_order(client, chain):
    everything = client.get("/vault/events", params={"limit": 200}).json()
    assert len(everything) == 12

    pages = all_pages(client, "/vault/events", limit=5)

    assert [len(page) for page in pages] == [5, 5, 2]
    assert [event for page in pages for event in page] == everything


def test_each_event_carries_its_position(client, chain):
    newest = client.get("/vault/events", params={"limit": 1}).json()[0]

    assert (newest["block_number"], newest["log_index"]) == (5, 4)
    assert newest["cursor"] == "5:4"


def test_a_cursor_inside_a_block_continues_within_that_block(client, chain):
    page = client.get("/vault/events", params={"before": "5:2"}).json()

    assert [(e["block_number"], e["log_index"]) for e in page[:4]] == [
        (5, 1),
        (5, 0),
        (3, 2),
        (3, 1),
    ]


def test_wallet_history_pages_too(client, chain):
    everything = client.get(f"/wallets/{ALICE}/events", params={"limit": 200}).json()
    assert len(everything) == 7

    pages = all_pages(client, f"/wallets/{ALICE}/events", limit=3)

    assert [event for page in pages for event in page] == everything
    assert {event["wallet"] for page in pages for event in page} == {ALICE}


def test_new_events_do_not_shift_the_next_page(client, sessions, chain):
    first = client.get("/vault/events", params={"limit": 4}).json()
    expected_next = client.get(
        "/vault/events", params={"limit": 4, "before": first[-1]["cursor"]}
    ).json()

    chain.mine(("Staked", BOB, E18), ("Staked", ALICE, E18))
    index_all(sessions, chain)
    after = client.get("/vault/events", params={"limit": 4, "before": first[-1]["cursor"]}).json()

    # Offset paging would now repeat two events from the first page.
    assert [e["cursor"] for e in after] == [e["cursor"] for e in expected_next]


@pytest.mark.parametrize(
    "cursor", ["", "5", "5:", ":4", "five:4", "5:4:1", "-1:0", "5:-4", "٥:4", "x" * 41]
)
def test_malformed_cursors_are_rejected(client, cursor):
    assert client.get("/vault/events", params={"before": cursor}).status_code == 422
    assert client.get(f"/wallets/{BOB}/events", params={"before": cursor}).status_code == 422


def test_a_cursor_beyond_bigint_is_rejected_not_a_server_error(client):
    too_big = f"{2**63}:0"
    assert client.get("/vault/events", params={"before": too_big}).status_code == 422
    assert client.get("/vault/events", params={"before": f"0:{2**63}"}).status_code == 422
    assert client.get("/vault/events", params={"before": f"{2**63 - 1}:0"}).status_code == 200
