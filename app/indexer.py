"""Follows the chain and rolls back cleanly when it forks.

Each write commits together with the cursor, so a crash can never leave events without their block
or skip a block. Fork detection compares the next block's parent hash with the stored hash of the
previous block.

Two modes: blocks too old to reorg (deeper than max_reorg_depth) are fetched in large log ranges,
which is far cheaper when catching up. Blocks near the head are processed one at a time, because
that is where forks need to be caught.

Only the hashes of the last max_reorg_depth blocks are kept. A rollback never walks further back
than that, so older hashes would never be read again and the table would grow with the chain.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from prometheus_client import start_http_server
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.chain import BlockRef, ChainEvent, ChainReader, RangeTooLarge, RpcUnavailable, Web3Chain
from app.config import get_settings
from app.db import make_engine, make_session_factory
from app.metrics import BLOCKS_INDEXED, EVENTS_INDEXED, RECONCILE_ERRORS, REORGS, SYNC_SECONDS
from app.models import IndexedBlock, IndexerState, Reorg, VaultEvent
from app.reconcile import reconcile

log = logging.getLogger("stakelens.indexer")

ADVISORY_LOCK_ID = 7_201_455
MAX_BACKOFF_SECONDS = 30.0


class DeepReorgError(RuntimeError):
    """The fork is deeper than we are willing to unwind automatically. Needs an operator."""


@dataclass
class SyncResult:
    blocks: int = 0
    events: int = 0
    reorgs: int = 0
    pruned: int = 0


class Indexer:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        chain: ChainReader,
        start_block: int = 0,
        batch_size: int = 100,
        max_reorg_depth: int = 64,
        log_range_size: int = 2000,
    ) -> None:
        self._sessions = session_factory
        self._chain = chain
        self._start_block = start_block
        self._batch_size = batch_size
        self._max_reorg_depth = max_reorg_depth
        self._log_range_size = log_range_size

    def sync_once(self) -> SyncResult:
        with SYNC_SECONDS.time():
            result = self._sync()
        BLOCKS_INDEXED.inc(result.blocks)
        EVENTS_INDEXED.inc(result.events)
        REORGS.inc(result.reorgs)
        return result

    def _sync(self) -> SyncResult:
        result = SyncResult()
        head = self._chain.head_number()

        with self._sessions.begin() as session:
            state = self._state(session)
            # After a failover the node answering may be a backup a few blocks behind. Storing its
            # lower head would make confirmed events show as pending again, so the stored head only
            # moves up. A real fork resets it instead, in _roll_back.
            state.chain_head = max(state.chain_head, head)
            state.updated_at = func.now()
            if self._tip_is_on_another_fork(session, state, head) and self._roll_back(
                session, state, head
            ):
                result.reorgs += 1

        while result.blocks < self._batch_size:
            with self._sessions.begin() as session:
                state = self._state(session)
                number = state.last_block + 1
                safe_head = head - self._max_reorg_depth
                if number <= safe_head:
                    self._store_range(session, state, number, safe_head, result)
                    continue

                block = self._chain.block(number) if number <= head else None
                if block is None:
                    break
                previous = session.get(IndexedBlock, number - 1)
                if previous is not None and previous.hash != block.parent_hash:
                    if not self._roll_back(session, state, head):
                        # The node no longer disagrees with what we stored: it answered from
                        # another branch a moment ago. Ask again on the next pass.
                        break
                    result.reorgs += 1
                    continue
                events = self._chain.events(block.hash)
                self._store_events(session, block, events)
                self._store_block(session, state, block)
                result.events += len(events)
                result.blocks += 1

        if result.blocks:
            result.pruned = self._prune()
        return result

    def _prune(self) -> int:
        """Deletes stored block hashes too deep for any rollback to look at again.

        _find_common_ancestor stops at max_reorg_depth below the tip, so the oldest hash it can
        read is at last_block - max_reorg_depth. That one and everything above it are kept.
        """
        with self._sessions.begin() as session:
            last_block = session.scalar(select(IndexerState.last_block))
            if last_block is None:
                return 0
            return session.execute(
                delete(IndexedBlock).where(IndexedBlock.number < last_block - self._max_reorg_depth)
            ).rowcount

    def _state(self, session: Session) -> IndexerState:
        state = session.scalar(select(IndexerState).with_for_update())
        if state is None:
            state = IndexerState(id=1, last_block=self._start_block - 1, chain_head=0)
            session.add(state)
            session.flush()
        return state

    def _tip_is_on_another_fork(self, session: Session, state: IndexerState, head: int) -> bool:
        """True only when a block hash disagrees with what we stored.

        A head below our tip is not evidence on its own, because a backup RPC node may simply be a
        few blocks behind. So compare at the highest height both sides have. If the chain really
        did get shorter, the disagreement shows up as soon as a competing block is mined there.
        """
        stored = session.scalar(
            select(IndexedBlock)
            .where(IndexedBlock.number <= min(state.last_block, head))
            .order_by(IndexedBlock.number.desc())
            .limit(1)
        )
        if stored is None:
            return False
        canonical = self._chain.block(stored.number)
        return canonical is not None and canonical.hash != stored.hash

    def _store_events(self, session: Session, block: BlockRef, events: list[ChainEvent]) -> None:
        rows = [
            {
                "block_number": block.number,
                "block_hash": block.hash,
                "block_time": block.timestamp,
                "tx_hash": event.tx_hash,
                "log_index": event.log_index,
                "name": event.name,
                "wallet": event.wallet,
                "amount": Decimal(event.amount),
            }
            for event in events
        ]
        if rows:
            session.execute(insert(VaultEvent).on_conflict_do_nothing(), rows)

    def _store_block(self, session: Session, state: IndexerState, block: BlockRef) -> None:
        session.add(
            IndexedBlock(number=block.number, hash=block.hash, parent_hash=block.parent_hash)
        )
        state.last_block = block.number

    def _store_range(
        self, session: Session, state: IndexerState, first: int, safe_head: int, result: SyncResult
    ) -> None:
        last = min(first + self._log_range_size - 1, safe_head)
        try:
            located = self._chain.events_in_range(first, last)
        except RangeTooLarge:
            if self._log_range_size == 1:
                raise
            self._log_range_size = max(self._log_range_size // 2, 1)
            log.info("provider limit hit, log range is now %d blocks", self._log_range_size)
            return

        # Only blocks holding events need a header, for their timestamp. Everything else in the
        # range is skipped, which is where the saving comes from.
        by_block: dict[int, list[ChainEvent]] = {}
        log_hashes: dict[int, set[str]] = {}
        for item in located:
            by_block.setdefault(item.block_number, []).append(item.event)
            log_hashes.setdefault(item.block_number, set()).add(item.block_hash)
        headers: dict[int, BlockRef] = {}
        for number, events in by_block.items():
            block = headers[number] = self._require_block(number)
            # The logs and the header are separate calls and may be answered by different nodes.
            # If they name different blocks, one node is on another branch: store neither answer
            # and let the next pass ask again, rather than file the events under a wrong hash.
            if log_hashes[number] != {block.hash}:
                raise RpcUnavailable(f"nodes disagree on block {number}, retrying")
            self._store_events(session, block, events)
            if number != last:
                session.add(
                    IndexedBlock(
                        number=block.number, hash=block.hash, parent_hash=block.parent_hash
                    )
                )
        # Reuse the header already checked against the logs: a second lookup may reach a node on
        # another branch and store a hash the events were not filed under.
        self._store_block(session, state, headers.get(last) or self._require_block(last))
        result.blocks += last - first + 1
        result.events += len(located)

    def _require_block(self, number: int) -> BlockRef:
        block = self._chain.block(number)
        if block is None:
            raise RpcUnavailable(f"node has no block {number}")
        return block

    def _roll_back(self, session: Session, state: IndexerState, head: int) -> bool:
        """Returns False when the stored tip turns out to be canonical after all.

        That happens when the node switched branches between two lookups. Nothing is removed and
        no reorg is recorded, because none of the stored data was wrong.
        """
        old_tip = state.last_block
        ancestor = self._find_common_ancestor(session, old_tip)
        if ancestor == old_tip:
            return False
        depth = old_tip - ancestor

        removed = session.scalars(
            delete(VaultEvent)
            .where(VaultEvent.block_number > ancestor)
            .returning(VaultEvent.wallet)
        ).all()
        session.execute(delete(IndexedBlock).where(IndexedBlock.number > ancestor))
        state.last_block = ancestor
        # The highest head seen may have belonged to the abandoned branch, which can be longer
        # than the one that won. Take this node's head as it is, even if lower: understating
        # confirmations for a moment is safe, overstating them is not.
        state.chain_head = head
        session.add(
            Reorg(
                old_tip=old_tip,
                ancestor_block=ancestor,
                depth=depth,
                events_removed=len(removed),
                wallets_affected=sorted(set(removed)),
            )
        )
        log.warning(
            "reorg: rolled back %d blocks to %d, removed %d events",
            depth,
            ancestor,
            len(removed),
        )
        return True

    def _find_common_ancestor(self, session: Session, tip: int) -> int:
        # Blocks indexed in range mode are not all stored, so walk the stored ones only. Nothing
        # deeper than max_reorg_depth is ever compared, so only those rows are read, and _prune
        # deletes the rest.
        for stored in session.scalars(
            select(IndexedBlock)
            .where(
                IndexedBlock.number <= tip,
                IndexedBlock.number >= tip - self._max_reorg_depth,
            )
            .order_by(IndexedBlock.number.desc())
        ):
            canonical = self._chain.block(stored.number)
            if canonical is not None and canonical.hash == stored.hash:
                return stored.number
        if tip - (self._start_block - 1) <= self._max_reorg_depth:
            return self._start_block - 1
        raise DeepReorgError(f"no common ancestor within {self._max_reorg_depth} blocks of {tip}")


class MainLoop:
    """One pass of the indexer process at a time, so the loop can be driven step by step in tests.

    The reconciliation check is a separate concern from indexing. If it fails, for example because
    the node cannot serve contract state at an older block while the indexer catches up, that is
    logged and counted and the check waits for its next slot. It never puts indexing into backoff.
    """

    def __init__(
        self,
        sessions: sessionmaker[Session],
        indexer: Indexer,
        chain: ChainReader,
        poll_seconds: float,
        reconcile_seconds: float,
        confirmations: int,
        start_block: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sessions = sessions
        self._indexer = indexer
        self._chain = chain
        self._poll_seconds = poll_seconds
        self._reconcile_seconds = reconcile_seconds
        self._confirmations = confirmations
        self._start_block = start_block
        self._clock = clock
        self._sleep = sleep
        self._backoff = poll_seconds
        self._next_reconcile = clock() + reconcile_seconds

    def step(self) -> None:
        try:
            result = self._indexer.sync_once()
        except RpcUnavailable as exc:
            log.warning("%s, retrying in %.1fs", exc, self._backoff)
            self._sleep(self._backoff)
            self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
            return
        self._backoff = self._poll_seconds

        if self._clock() >= self._next_reconcile:
            self._reconcile()
            self._next_reconcile = self._clock() + self._reconcile_seconds

        if result.blocks or result.reorgs:
            log.info(
                "indexed %d blocks, %d events, %d reorgs",
                result.blocks,
                result.events,
                result.reorgs,
            )
        else:
            self._sleep(self._poll_seconds)

    def _reconcile(self) -> None:
        try:
            reconcile(self._sessions, self._chain, self._confirmations, self._start_block)
        except Exception as exc:  # Whatever went wrong, indexing must carry on.
            RECONCILE_ERRORS.inc()
            # Only the type: messages from the RPC layer can contain a provider URL and its key.
            log.warning(
                "reconciliation failed (%s), next try in %.0fs",
                type(exc).__name__,
                self._reconcile_seconds,
            )


def run_forever(
    engine: Engine,
    sessions: sessionmaker[Session],
    indexer: Indexer,
    chain: ChainReader,
    poll_seconds: float,
    reconcile_seconds: float,
    confirmations: int,
    start_block: int,
) -> None:
    loop = MainLoop(
        sessions, indexer, chain, poll_seconds, reconcile_seconds, confirmations, start_block
    )
    # The lock is held by this connection for the life of the process, so a second indexer
    # started by mistake exits instead of racing the first one.
    with engine.connect() as lock_connection:
        acquired = lock_connection.scalar(
            text("SELECT pg_try_advisory_lock(:id)"), {"id": ADVISORY_LOCK_ID}
        )
        if not acquired:
            raise SystemExit("another indexer is already running against this database")
        lock_connection.commit()

        while True:
            try:
                loop.step()
            except DeepReorgError:
                log.exception("stopping: operator action required")
                raise


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    if not settings.vault_address:
        raise SystemExit("VAULT_ADDRESS is not set. Run scripts/deploy.py first.")
    engine = make_engine(settings.database_url)
    sessions = make_session_factory(engine)
    chain = Web3Chain(settings.rpc_urls, settings.vault_address)
    indexer = Indexer(
        sessions,
        chain,
        start_block=settings.start_block,
        batch_size=settings.batch_size,
        max_reorg_depth=settings.max_reorg_depth,
        log_range_size=settings.log_range_size,
    )
    if settings.indexer_metrics_port:
        start_http_server(settings.indexer_metrics_port, addr="127.0.0.1")
    run_forever(
        engine,
        sessions,
        indexer,
        chain,
        settings.poll_seconds,
        settings.reconcile_seconds,
        settings.confirmations,
        settings.start_block,
    )


if __name__ == "__main__":
    main()
