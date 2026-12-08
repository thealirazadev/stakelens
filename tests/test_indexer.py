from collections import Counter

import pytest
from sqlalchemy import delete, event, func, select

from app import queries
from app.chain import BlockRef, LocatedEvent, RpcUnavailable
from app.indexer import DeepReorgError, Indexer
from app.models import IndexedBlock, IndexerState, Reorg, VaultEvent
from tests.fakes import ALICE, BOB, FakeChain

E18 = 10**18


def make_indexer(sessions, chain, **kwargs) -> Indexer:
    return Indexer(sessions, chain, **kwargs)


def drain(indexer: Indexer) -> None:
    while indexer.sync_once().blocks:
        pass


def staked(sessions, wallet: str) -> int:
    with sessions() as session:
        return int(queries.wallet_position(session, wallet, 1)["staked"]["wei"])


def test_indexes_events_and_derives_balances(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, 100 * E18), ("Staked", BOB, 50 * E18))
    chain.mine(("Unstaked", ALICE, 30 * E18))
    chain.mine(("RewardClaimed", ALICE, 2 * E18))

    drain(make_indexer(sessions, chain))

    assert staked(sessions, ALICE) == 70 * E18
    assert staked(sessions, BOB) == 50 * E18
    with sessions() as session:
        position = queries.wallet_position(session, ALICE, 1)
    assert position["rewards_claimed"]["tokens"] == "2"


def test_resyncing_with_nothing_new_changes_nothing(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    result = indexer.sync_once()

    assert (result.blocks, result.events, result.reorgs) == (0, 0, 0)
    assert staked(sessions, ALICE) == E18


def test_batch_size_limits_one_pass_and_resumes_from_cursor(sessions):
    chain = FakeChain()
    for _ in range(9):
        chain.mine()
    indexer = make_indexer(sessions, chain, batch_size=4)

    assert indexer.sync_once().blocks == 4
    with sessions() as session:
        assert session.scalar(select(IndexerState.last_block)) == 3

    drain(indexer)
    with sessions() as session:
        assert session.scalar(select(IndexerState.last_block)) == 9


def test_restart_continues_without_duplicates(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    drain(make_indexer(sessions, chain))

    chain.mine(("Staked", ALICE, E18))
    drain(make_indexer(sessions, chain))

    assert staked(sessions, ALICE) == 2 * E18


def test_starts_from_configured_block(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))  # block 1, before the start block
    chain.mine(("Staked", BOB, E18))  # block 2

    drain(make_indexer(sessions, chain, start_block=2))

    assert staked(sessions, ALICE) == 0
    assert staked(sessions, BOB) == E18


def test_reorg_during_catch_up_replaces_orphaned_events(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, 10 * E18))
    chain.mine(("Staked", ALICE, 99 * E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)
    assert staked(sessions, ALICE) == 109 * E18

    chain.fork_from(1)
    chain.mine(("Staked", BOB, 7 * E18))
    chain.mine()
    drain(indexer)

    assert staked(sessions, ALICE) == 10 * E18
    assert staked(sessions, BOB) == 7 * E18
    with sessions() as session:
        reorg = session.scalar(select(Reorg))
    assert (reorg.old_tip, reorg.ancestor_block, reorg.depth, reorg.events_removed) == (2, 1, 1, 1)
    assert reorg.wallets_affected == [ALICE]


def test_same_height_fork_is_detected_from_the_tip(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    chain.fork_from(0)
    chain.mine(("Staked", BOB, E18))  # Same height as our tip, so no new block to notice.
    drain(indexer)

    assert staked(sessions, ALICE) == 0
    assert staked(sessions, BOB) == E18


def test_chain_getting_shorter_rolls_back_once_a_competing_block_appears(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    chain.fork_from(1)
    indexer.sync_once()
    assert staked(sessions, ALICE) == 2 * E18  # No hash disagrees yet.

    chain.mine(("Staked", BOB, E18))
    drain(indexer)

    assert staked(sessions, ALICE) == E18
    assert staked(sessions, BOB) == E18


def test_fork_below_our_tip_is_caught_before_the_chain_regrows(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    chain.fork_from(2)
    chain.mine(("Staked", BOB, E18))  # Height 3, while our tip is still at 5.
    result = indexer.sync_once()

    assert result.reorgs == 1
    assert staked(sessions, ALICE) == 2 * E18
    assert staked(sessions, BOB) == E18


def test_fork_landing_in_the_middle_of_a_sync_leaves_no_orphaned_events(sessions):
    class ForksDuringSync(FakeChain):
        fork_when_reading: str | None = None

        def events(self, block_hash):
            events = super().events(block_hash)
            if block_hash == self.fork_when_reading:
                self.fork_when_reading = None
                self.fork_from(3)
                self.mine(("Staked", BOB, 2 * E18))
                self.mine(("Staked", BOB, 3 * E18))
            return events

    chain = ForksDuringSync()
    for _ in range(3):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    orphan = chain.mine(("Staked", ALICE, 100 * E18))  # Block 4, stored just before the fork.
    chain.mine(("Staked", ALICE, 100 * E18))
    chain.fork_when_reading = orphan.hash
    drain(indexer)

    assert staked(sessions, ALICE) == 3 * E18
    assert staked(sessions, BOB) == 5 * E18


def test_lagging_backup_node_is_not_mistaken_for_a_reorg(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    chain.hidden_blocks_above = 2  # The node we failed over to is three blocks behind.
    result = indexer.sync_once()

    assert result.reorgs == 0
    assert staked(sessions, ALICE) == 5 * E18
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Reorg)) == 0

    chain.hidden_blocks_above = None
    chain.mine(("Staked", ALICE, E18))
    drain(indexer)
    assert staked(sessions, ALICE) == 6 * E18


def test_deep_history_uses_log_ranges_and_far_fewer_calls(sessions):
    def build() -> FakeChain:
        chain = FakeChain()
        for number in range(500):
            chain.mine(*([("Staked", ALICE, E18)] if number % 100 == 0 else []))
        return chain

    ranged = build()
    drain(make_indexer(sessions, ranged, max_reorg_depth=10, batch_size=1000))
    assert staked(sessions, ALICE) == 5 * E18

    with sessions.begin() as session:
        for model in (VaultEvent, IndexedBlock, IndexerState):
            session.execute(delete(model))

    slow = build()
    drain(make_indexer(sessions, slow, max_reorg_depth=10_000, batch_size=1000))
    assert staked(sessions, ALICE) == 5 * E18

    assert sum(ranged.calls.values()) * 10 < sum(slow.calls.values())


def test_log_range_shrinks_to_fit_the_provider_limit(sessions):
    chain = FakeChain()
    for number in range(100):
        chain.mine(*([("Staked", ALICE, E18)] if number % 7 == 0 else []))
    chain.max_log_range = 10

    drain(make_indexer(sessions, chain, max_reorg_depth=5, log_range_size=64, batch_size=1000))

    assert staked(sessions, ALICE) == 15 * E18
    with sessions() as session:
        assert session.scalar(select(IndexerState.last_block)) == 100


def test_reorg_just_above_range_indexed_history_is_handled(sessions):
    chain = FakeChain()
    for _ in range(50):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain, max_reorg_depth=10, batch_size=1000)
    drain(indexer)

    chain.fork_from(45)
    for _ in range(8):
        chain.mine(("Staked", BOB, E18))
    drain(indexer)

    assert staked(sessions, ALICE) == 45 * E18
    assert staked(sessions, BOB) == 8 * E18
    with sessions() as session:
        total = queries.vault_stats(session, 1)["total_staked"]["wei"]
    assert int(total) == chain.total_staked(chain.head_number())


def test_multi_block_reorg_rewinds_to_common_ancestor(sessions):
    chain = FakeChain()
    for _ in range(6):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain)
    drain(indexer)

    chain.fork_from(2)
    for _ in range(5):
        chain.mine(("Staked", BOB, E18))
    drain(indexer)

    assert staked(sessions, ALICE) == 2 * E18
    assert staked(sessions, BOB) == 5 * E18
    with sessions() as session:
        canonical = session.scalars(select(IndexedBlock).order_by(IndexedBlock.number)).all()
    assert [block.hash for block in canonical] == [block.hash for block in chain.blocks]


def test_reorg_deeper_than_limit_stops_and_keeps_data(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain, max_reorg_depth=2)
    drain(indexer)

    chain.fork_from(1)
    for _ in range(6):
        chain.mine()

    with pytest.raises(DeepReorgError):
        indexer.sync_once()

    assert staked(sessions, ALICE) == 5 * E18
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Reorg)) == 0


def test_failed_block_write_leaves_cursor_untouched(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    block = chain.mine(("Staked", ALICE, E18))
    logs = chain.logs.pop(block.hash)

    with pytest.raises(KeyError):
        make_indexer(sessions, chain).sync_once()

    with sessions() as session:
        assert session.scalar(select(IndexerState.last_block)) == 1
        assert session.scalar(select(func.count()).select_from(VaultEvent)) == 1

    chain.logs[block.hash] = logs
    drain(make_indexer(sessions, chain))
    assert staked(sessions, ALICE) == 2 * E18


def test_confirmed_balance_excludes_recent_blocks(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, 10 * E18))  # block 1
    chain.mine(("Staked", ALICE, 5 * E18))  # block 2, the head
    drain(make_indexer(sessions, chain))

    with sessions() as session:
        two = queries.wallet_position(session, ALICE, confirmations=2)
        events = queries.recent_events(session, confirmations=2)

    assert two["staked"]["tokens"] == "15"
    assert two["confirmed_staked"]["tokens"] == "10"
    assert [(e["block_number"], e["confirmations"], e["status"]) for e in events] == [
        (2, 1, "pending"),
        (1, 2, "confirmed"),
    ]


@pytest.mark.parametrize(
    ("wei", "text"),
    [
        (0, "0"),
        (10**18, "1"),
        (1, "0.000000000000000001"),
        (1_500_000_000_000_000_000, "1.5"),
        (-(10**18), "-1"),
        (
            2**256 - 1,
            "115792089237316195423570985008687907853269984665640564039457.584007913129639935",
        ),
    ],
)
def test_format_units_is_exact(wei, text):
    assert queries.format_units(wei) == text


class SplitBrainChain(FakeChain):
    """Answers log ranges from a different branch than block headers, as two nodes on either side
    of a failover can when one of them is on a stale fork."""

    def __init__(self) -> None:
        super().__init__()
        self.stale_range_hashes = False

    def events_in_range(self, first: int, last: int) -> list[LocatedEvent]:
        located = super().events_in_range(first, last)
        if not self.stale_range_hashes:
            return located
        return [LocatedEvent(item.block_number, "0x" + "e" * 64, item.event) for item in located]


def test_range_logs_from_another_branch_than_the_headers_are_not_stored(sessions):
    chain = SplitBrainChain()
    for _ in range(30):
        chain.mine(("Staked", ALICE, E18))
    chain.stale_range_hashes = True
    indexer = make_indexer(sessions, chain, max_reorg_depth=5, batch_size=1000)

    with pytest.raises(RpcUnavailable):
        indexer.sync_once()

    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(VaultEvent)) == 0
        assert session.scalar(select(IndexerState.last_block)) in (None, -1)

    chain.stale_range_hashes = False
    drain(indexer)
    assert staked(sessions, ALICE) == 30 * E18
    with sessions() as session:
        stored = set(session.scalars(select(VaultEvent.block_hash)))
    assert stored <= {block.hash for block in chain.blocks}


def test_rollback_reads_only_the_hashes_within_reorg_depth(sessions):
    # A database indexed before pruning existed can hold millions of block hashes until its next
    # pass prunes them. Finding the common ancestor must not load all of them.
    chain = FakeChain()
    for _ in range(300):
        chain.mine()
    chain.mine(("Staked", ALICE, E18))
    # A large depth stores every block, as the indexer does near the head.
    drain(make_indexer(sessions, chain, max_reorg_depth=10_000, batch_size=1000))
    indexer = make_indexer(sessions, chain, max_reorg_depth=10, batch_size=1000)

    chain.fork_from(299)
    chain.mine(("Staked", BOB, E18))
    chain.mine()

    loaded = []

    @event.listens_for(sessions, "loaded_as_persistent")
    def count(_session, instance):
        if isinstance(instance, IndexedBlock):
            loaded.append(instance.number)

    try:
        drain(indexer)
    finally:
        event.remove(sessions, "loaded_as_persistent", count)

    assert staked(sessions, ALICE) == 0
    assert staked(sessions, BOB) == E18
    assert loaded and min(loaded) >= 300 - 10


def test_range_end_block_is_stored_with_the_header_its_logs_were_checked_against(sessions):
    # The last block of a log range is looked up once: its logs are checked against that header,
    # so the stored hash must be the same one, even if a second lookup would reach another node.
    class FlakyHeaders(FakeChain):
        def __init__(self) -> None:
            super().__init__()
            self.seen: Counter[int] = Counter()

        def block(self, number):
            found = super().block(number)
            self.seen[number] += 1
            if found is None or self.seen[number] != 2:
                return found
            return BlockRef(found.number, "0x" + "f" * 64, found.parent_hash, found.timestamp)

    chain = FlakyHeaders()
    for _ in range(30):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain, max_reorg_depth=5, log_range_size=10, batch_size=10)
    indexer.sync_once()  # One log range, blocks 0 to 9.

    with sessions() as session:
        stored = dict(session.execute(select(IndexedBlock.number, IndexedBlock.hash)).all())
        logged = dict(session.execute(select(VaultEvent.block_number, VaultEvent.block_hash)).all())
    # Blocks deeper than max_reorg_depth below the tip are pruned, so compare where both exist.
    assert 9 in logged and 9 in stored
    assert all(stored[number] == logged[number] for number in stored.keys() & logged.keys())


def test_a_fork_that_resolves_back_before_the_rollback_records_no_reorg(sessions):
    # The node shows a competing block 4, then settles back on the branch we already stored
    # before the rollback looks for the common ancestor. Nothing is rolled back, so nothing
    # should be recorded as a reorg.
    class FlipsBack(FakeChain):
        competing: BlockRef | None = None

        def block(self, number):
            if number == 4 and self.competing is not None:
                competing, self.competing = self.competing, None
                return competing
            return super().block(number)

    chain = FlipsBack()
    for _ in range(4):
        chain.mine(("Staked", ALICE, E18))
    indexer = make_indexer(sessions, chain, batch_size=4)
    indexer.sync_once()  # Blocks 0 to 3.

    real = chain.blocks[4]
    chain.competing = BlockRef(4, "0x" + "c" * 64, "0x" + "d" * 64, real.timestamp)
    result = indexer.sync_once()

    assert result.reorgs == 0
    drain(indexer)
    assert staked(sessions, ALICE) == 4 * E18
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Reorg)) == 0


def stored_blocks(sessions) -> list[int]:
    with sessions() as session:
        return list(session.scalars(select(IndexedBlock.number).order_by(IndexedBlock.number)))


def test_block_hashes_deeper_than_the_reorg_limit_are_pruned(sessions):
    chain = FakeChain()
    indexer = make_indexer(sessions, chain, max_reorg_depth=5)
    for _ in range(30):
        chain.mine(("Staked", ALICE, E18))
        indexer.sync_once()

    assert stored_blocks(sessions) == list(range(25, 31))
    assert staked(sessions, ALICE) == 30 * E18


def test_range_indexed_history_is_pruned_too(sessions):
    chain = FakeChain()
    for _ in range(200):
        chain.mine(("Staked", ALICE, E18))

    drain(make_indexer(sessions, chain, max_reorg_depth=10, batch_size=1000))

    assert stored_blocks(sessions) == list(range(190, 201))
    assert staked(sessions, ALICE) == 200 * E18


def test_reorg_at_the_full_depth_still_unwinds_after_pruning(sessions):
    chain = FakeChain()
    indexer = make_indexer(sessions, chain, max_reorg_depth=5)
    for _ in range(30):
        chain.mine(("Staked", ALICE, E18))
        indexer.sync_once()

    chain.fork_from(25)  # The deepest block a rollback may return to.
    for _ in range(6):
        chain.mine(("Staked", BOB, E18))
    drain(indexer)

    assert staked(sessions, ALICE) == 25 * E18
    assert staked(sessions, BOB) == 6 * E18
    with sessions() as session:
        reorg = session.scalar(select(Reorg))
    assert (reorg.old_tip, reorg.ancestor_block, reorg.depth) == (30, 25, 5)


def test_reorg_past_the_pruned_depth_stops_and_keeps_data(sessions):
    chain = FakeChain()
    indexer = make_indexer(sessions, chain, max_reorg_depth=5)
    for _ in range(30):
        chain.mine(("Staked", ALICE, E18))
        indexer.sync_once()

    chain.fork_from(24)
    for _ in range(7):
        chain.mine()

    with pytest.raises(DeepReorgError):
        indexer.sync_once()
    assert staked(sessions, ALICE) == 30 * E18
