"""The stored chain head drives every confirmation count, so it must not drop on a failover."""

from app import queries
from app.indexer import Indexer
from app.models import IndexerState
from tests.fakes import ALICE, BOB, FakeChain

E18 = 10**18
CONFIRMATIONS = 3


def drain(indexer: Indexer) -> None:
    while indexer.sync_once().blocks:
        pass


def stored_head(sessions) -> int:
    with sessions() as session:
        return session.get(IndexerState, 1).chain_head


def statuses(sessions) -> list[tuple[int, int, str]]:
    with sessions() as session:
        events = queries.recent_events(session, CONFIRMATIONS)
    return [(e["block_number"], e["confirmations"], e["status"]) for e in events]


def test_failing_over_to_a_lagging_node_keeps_confirmed_events_confirmed(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    indexer = Indexer(sessions, chain)
    drain(indexer)
    before = statuses(sessions)
    assert before[-3:] == [(3, 3, "confirmed"), (2, 4, "confirmed"), (1, 5, "confirmed")]
    with sessions() as session:
        confirmed = queries.wallet_position(session, ALICE, CONFIRMATIONS)["confirmed_staked"]

    chain.hidden_blocks_above = 2  # The backup we failed over to is three blocks behind.
    indexer.sync_once()

    assert stored_head(sessions) == 5
    assert statuses(sessions) == before
    with sessions() as session:
        assert queries.wallet_position(session, ALICE, CONFIRMATIONS)["confirmed_staked"] == (
            confirmed
        )
        assert queries.sync_position(session)["chain_head"] == 5

    chain.hidden_blocks_above = None
    chain.mine()
    drain(indexer)
    assert stored_head(sessions) == 6


def test_a_fork_onto_a_shorter_chain_lowers_the_head(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    indexer = Indexer(sessions, chain)
    drain(indexer)
    assert stored_head(sessions) == 5

    chain.fork_from(2)
    chain.mine(("Staked", BOB, E18))  # The winning branch is only three blocks long.
    result = indexer.sync_once()

    assert result.reorgs == 1
    assert stored_head(sessions) == 3
    assert statuses(sessions) == [
        (3, 1, "pending"),
        (2, 2, "pending"),
        (1, 3, "confirmed"),
    ]


def test_a_fork_found_mid_sync_also_takes_the_nodes_head(sessions):
    class ForksDuringSync(FakeChain):
        fork_when_reading: str | None = None

        def events(self, block_hash):
            events = super().events(block_hash)
            if block_hash == self.fork_when_reading:
                self.fork_when_reading = None
                self.fork_from(3)
                self.mine(("Staked", BOB, E18))
                self.mine(("Staked", BOB, E18))
            return events

    chain = ForksDuringSync()
    for _ in range(3):
        chain.mine(("Staked", ALICE, E18))
    indexer = Indexer(sessions, chain)
    drain(indexer)
    with sessions.begin() as session:
        session.get(IndexerState, 1).chain_head = 9  # Seen on a branch that is about to lose.

    orphan = chain.mine(("Staked", ALICE, E18))
    chain.mine()
    chain.fork_when_reading = orphan.hash
    result = indexer.sync_once()

    assert result.reorgs == 1
    assert stored_head(sessions) == 5
