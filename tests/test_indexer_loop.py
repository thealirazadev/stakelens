"""Drives the indexer's main loop step by step with a fake clock, without the advisory lock."""

import pytest
from sqlalchemy import func, select

from app.chain import RpcUnavailable
from app.indexer import MAX_BACKOFF_SECONDS, DeepReorgError, Indexer, MainLoop
from app.metrics import RECONCILE_ERRORS
from app.models import IndexerState, Reconciliation
from tests.fakes import ALICE, FakeChain

E18 = 10**18


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class BrokenStateReads(FakeChain):
    """Serves blocks and logs but cannot answer contract calls, like a node without archive data."""

    def total_staked(self, block: int) -> int:
        raise RpcUnavailable("all 1 rpc endpoints failed")


def make_loop(sessions, chain, clock) -> MainLoop:
    # One block per pass, so the number of steps controls how far indexing gets.
    indexer = Indexer(sessions, chain, batch_size=1)
    return MainLoop(
        sessions,
        indexer,
        chain,
        poll_seconds=1.0,
        reconcile_seconds=10.0,
        confirmations=1,
        start_block=0,
        clock=clock,
        sleep=clock.sleep,
    )


def last_block(sessions) -> int:
    with sessions() as session:
        return session.scalar(select(IndexerState.last_block))


def reconciliations(sessions) -> int:
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(Reconciliation))


def test_failed_reconciliation_does_not_slow_indexing(sessions):
    chain = BrokenStateReads()
    for _ in range(20):
        chain.mine(("Staked", ALICE, E18))
    clock = Clock()
    loop = make_loop(sessions, chain, clock)
    clock.now = 10.0  # The first check is due on the first step.
    errors_before = RECONCILE_ERRORS._value.get()

    for _ in range(21):
        loop.step()

    assert last_block(sessions) == 20
    assert clock.slept == []  # Every step indexed a block, so none of them waited.
    assert RECONCILE_ERRORS._value.get() == errors_before + 1


def test_failed_reconciliation_waits_for_its_next_slot(sessions):
    chain = BrokenStateReads()
    clock = Clock()
    loop = make_loop(sessions, chain, clock)
    errors_before = RECONCILE_ERRORS._value.get()

    for _ in range(25):  # Indexes the genesis block, then idles one poll interval per step.
        loop.step()

    assert clock.slept == [1.0] * 24
    # Due at 10s and 20s; never retried on every step.
    assert RECONCILE_ERRORS._value.get() == errors_before + 2


def test_successful_reconciliation_is_recorded_on_schedule(sessions):
    chain = FakeChain()
    chain.mine(("Staked", ALICE, E18))
    clock = Clock()
    loop = make_loop(sessions, chain, clock)

    for _ in range(25):
        loop.step()

    assert reconciliations(sessions) == 2
    with sessions() as session:
        assert all(session.scalars(select(Reconciliation.ok)))


def test_rpc_outage_backs_off_and_recovers(sessions):
    class Down(FakeChain):
        down = True

        def head_number(self) -> int:
            if self.down:
                raise RpcUnavailable("all 1 rpc endpoints failed")
            return super().head_number()

    chain = Down()
    chain.mine(("Staked", ALICE, E18))
    clock = Clock()
    loop = make_loop(sessions, chain, clock)

    for _ in range(7):
        loop.step()
    assert clock.slept == [1.0, 2.0, 4.0, 8.0, 16.0, MAX_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS]

    chain.down = False
    loop.step()
    loop.step()
    loop.step()
    assert last_block(sessions) == 1
    assert clock.slept[-1] == 1.0  # Back to the normal poll interval.


def test_deep_reorg_still_stops_the_loop(sessions):
    chain = FakeChain()
    for _ in range(5):
        chain.mine(("Staked", ALICE, E18))
    clock = Clock()
    indexer = Indexer(sessions, chain, max_reorg_depth=2)
    loop = MainLoop(sessions, indexer, chain, 1.0, 10.0, 1, 0, clock=clock, sleep=clock.sleep)
    loop.step()
    chain.fork_from(1)
    for _ in range(6):
        chain.mine()

    with pytest.raises(DeepReorgError):
        loop.step()
