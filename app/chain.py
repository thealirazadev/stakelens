"""The only module the indexer uses to read from an Ethereum node."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol, TypeVar

import requests
from web3 import Web3
from web3.exceptions import (
    BlockNotFound,
    ContractLogicError,
    TransactionNotFound,
    Web3Exception,
    Web3RPCError,
)

from app.metrics import RPC_ERRORS, RPC_FAILOVERS

log = logging.getLogger("stakelens.chain")

T = TypeVar("T")

# Gas is estimated against the current block. A vault call landing later can cost a fixed amount
# more, because the reward accumulator, the user's checkpoint, and their accrued reward can each go
# from zero to non-zero. A percentage alone fails on cheap calls, so this adds a flat allowance.
# tests/test_chain_e2e.py measures the worst case for every vault action. Unused gas is refunded.
GAS_BUFFER_PERCENT = 120
GAS_BUFFER_FLAT = 70_000


def with_gas_buffer(estimate: int) -> int:
    return estimate * GAS_BUFFER_PERCENT // 100 + GAS_BUFFER_FLAT


EVENT_SIGNATURES = {
    "Staked": "Staked(address,uint256)",
    "Unstaked": "Unstaked(address,uint256)",
    "RewardClaimed": "RewardClaimed(address,uint256)",
}
EVENT_NAME_BY_TOPIC = {
    Web3.keccak(text=signature).to_0x_hex(): name for name, signature in EVENT_SIGNATURES.items()
}
VAULT_READ_ABI = [
    {
        "type": "function",
        "name": "totalStaked",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "type": "function",
        "name": "stakedOf",
        "stateMutability": "view",
        "inputs": [{"name": "user", "type": "address"}],
        "outputs": [{"type": "uint256"}],
    },
]

# Providers word this differently. Rate limits are excluded on purpose: they should fail over,
# and a smaller range would not help.
_RANGE_ERROR_HINTS = ("range", "too many", "more than", "limit exceeded", "exceeds")
_NOT_RANGE_HINTS = ("rate", "too many requests", "compute unit", "capacity", "credits")

# Some providers report a rate limit as a JSON-RPC error rather than as HTTP 429.
_RATE_LIMIT_HINTS = ("rate limit", "rate-limit", "too many requests", "compute unit", "credits")
_RATE_LIMIT_CODES = (429,)

# A node that answers with a JSON-RPC error is up. It just could not serve that request, say a
# block it has not seen or state it has pruned. The call moves on to the next endpoint, but one
# refusal is no reason to send all traffic elsewhere for a minute. A run of them is.
REFUSALS_BEFORE_REST = 3
# The most a provider's Retry-After can keep an endpoint out of use, in case it sends nonsense.
MAX_RETRY_AFTER_SECONDS = 300.0


class RpcUnavailable(RuntimeError):
    """Every configured endpoint failed. Safe to retry later."""


class RangeTooLarge(Exception):
    """The provider refused the size of an eth_getLogs block range."""


@dataclass(frozen=True)
class BlockRef:
    number: int
    hash: str
    parent_hash: str
    timestamp: datetime


@dataclass(frozen=True)
class ChainEvent:
    tx_hash: str
    log_index: int
    name: str
    wallet: str
    amount: int


@dataclass(frozen=True)
class LocatedEvent:
    block_number: int
    block_hash: str
    event: ChainEvent


class ChainReader(Protocol):
    def head_number(self) -> int: ...

    def block(self, number: int) -> BlockRef | None: ...

    def events(self, block_hash: str) -> list[ChainEvent]: ...

    def events_in_range(self, first: int, last: int) -> list[LocatedEvent]: ...

    def total_staked(self, block: int) -> int: ...

    def staked_of(self, wallet: str, block: int) -> int: ...


class Endpoints:
    """Sends each call to the first healthy node, in the order configured.

    A failed endpoint is left alone for a while, then tried again so traffic returns to the
    primary. Until then it is still tried as a last resort, unless it rate limited us and said
    when to come back (Retry-After): calling it earlier would only extend the limit.

    RPC URLs usually contain an API key, so endpoints are only ever logged by position.
    """

    def __init__(self, urls: list[str], retry_after_seconds: float = 60.0) -> None:
        if not urls:
            raise ValueError("at least one RPC URL is required")
        # web3's built-in retries are off: moving to the next endpoint is faster than waiting.
        self.clients = [
            Web3(
                Web3.HTTPProvider(
                    url, request_kwargs={"timeout": 15}, exception_retry_configuration=None
                )
            )
            for url in urls
        ]
        self._retry_after = retry_after_seconds
        self._down_until = [0.0] * len(urls)
        self._closed_until = [0.0] * len(urls)
        self._refusals = [0] * len(urls)

    def call(self, fn: Callable[[Web3], T]) -> T:
        now = time.monotonic()
        usable = [i for i, until in enumerate(self._closed_until) if until <= now]
        healthy = [i for i in usable if self._down_until[i] <= now]
        resting = [i for i in usable if self._down_until[i] > now]

        for position, index in enumerate(healthy + resting):
            try:
                result = fn(self.clients[index])
            except (
                BlockNotFound,
                TransactionNotFound,
                ContractLogicError,
                RangeTooLarge,
            ):
                raise  # Real answers from a working node, not endpoint failures.
            except Web3RPCError as exc:
                self._refused(index, exc)
                continue
            except (requests.RequestException, Web3Exception, ValueError) as exc:
                self._failed(index, exc)
                continue
            if position > 0:
                RPC_FAILOVERS.inc()
            self._down_until[index] = 0.0
            self._refusals[index] = 0
            return result

        if not usable:
            raise RpcUnavailable(f"all {len(self.clients)} rpc endpoints asked us to wait")
        raise RpcUnavailable(f"all {len(self.clients)} rpc endpoints failed")

    def _failed(self, index: int, exc: Exception) -> None:
        """The endpoint could not be reached or answered with an HTTP error."""
        RPC_ERRORS.labels(endpoint=str(index)).inc()
        now = time.monotonic()
        wait = retry_after(exc)
        if wait is not None:
            self._closed_until[index] = now + wait
            self._down_until[index] = now + wait
            log.warning(
                "rpc endpoint %d failed: %s, not calling it for %.0fs",
                index,
                type(exc).__name__,
                wait,
            )
            return
        self._down_until[index] = now + self._retry_after
        log.warning("rpc endpoint %d failed: %s", index, type(exc).__name__)

    def _refused(self, index: int, exc: Web3RPCError) -> None:
        """The endpoint is up but answered this request with a JSON-RPC error."""
        RPC_ERRORS.labels(endpoint=str(index)).inc()
        self._refusals[index] += 1
        if is_rate_limit(exc) or self._refusals[index] >= REFUSALS_BEFORE_REST:
            self._down_until[index] = time.monotonic() + self._retry_after
        log.warning("rpc endpoint %d refused a call: %s", index, type(exc).__name__)


def retry_after(exc: Exception) -> float | None:
    """Seconds an HTTP error's Retry-After header asks us to wait, if it has a usable one."""
    response = getattr(exc, "response", None)
    if not isinstance(exc, requests.HTTPError) or response is None:
        return None
    value = (response.headers.get("Retry-After") or "").strip()
    if not value:
        return None
    if value.isdigit():
        seconds = float(value)
    else:
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = (moment - datetime.now(UTC)).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def is_rate_limit(exc: Web3RPCError) -> bool:
    error = (exc.rpc_response or {}).get("error")
    if isinstance(error, dict) and error.get("code") in _RATE_LIMIT_CODES:
        return True
    text = str(exc).lower()
    return any(hint in text for hint in _RATE_LIMIT_HINTS)


class Web3Chain:
    def __init__(self, rpc_urls: str | list[str], vault_address: str) -> None:
        urls = [rpc_urls] if isinstance(rpc_urls, str) else rpc_urls
        self._endpoints = Endpoints(urls)
        self._vault = Web3.to_checksum_address(vault_address)

    def _vault_contract(self, w3: Web3):
        return w3.eth.contract(address=self._vault, abi=VAULT_READ_ABI)

    def head_number(self) -> int:
        return self._endpoints.call(lambda w3: w3.eth.block_number)

    def block(self, number: int) -> BlockRef | None:
        try:
            raw = self._endpoints.call(lambda w3: w3.eth.get_block(number))
        except BlockNotFound:
            return None
        return BlockRef(
            number=raw["number"],
            hash=raw["hash"].to_0x_hex(),
            parent_hash=raw["parentHash"].to_0x_hex(),
            timestamp=datetime.fromtimestamp(raw["timestamp"], UTC),
        )

    def events(self, block_hash: str) -> list[ChainEvent]:
        # Filtering by block hash rather than number means the node either answers for exactly
        # this block or errors out. It can never return logs from a competing fork.
        logs = self._endpoints.call(
            lambda w3: w3.eth.get_logs(
                {
                    "blockHash": block_hash,
                    "address": self._vault,
                    "topics": [list(EVENT_NAME_BY_TOPIC)],
                }
            )
        )
        return [decode_log(log_entry) for log_entry in logs]

    def events_in_range(self, first: int, last: int) -> list[LocatedEvent]:
        def query(w3: Web3):
            try:
                return w3.eth.get_logs(
                    {
                        "fromBlock": first,
                        "toBlock": last,
                        "address": self._vault,
                        "topics": [list(EVENT_NAME_BY_TOPIC)],
                    }
                )
            except Web3RPCError as exc:
                if is_range_error(str(exc)):
                    raise RangeTooLarge(str(exc)) from exc
                raise

        return [
            LocatedEvent(
                block_number=log_entry["blockNumber"],
                block_hash=log_entry["blockHash"].to_0x_hex(),
                event=decode_log(log_entry),
            )
            for log_entry in self._endpoints.call(query)
        ]

    def total_staked(self, block: int) -> int:
        return self._endpoints.call(
            lambda w3: self._vault_contract(w3).functions.totalStaked().call(block_identifier=block)
        )

    def staked_of(self, wallet: str, block: int) -> int:
        return self._endpoints.call(
            lambda w3: self._vault_contract(w3)
            .functions.stakedOf(wallet)
            .call(block_identifier=block)
        )


def is_range_error(message: str) -> bool:
    text = message.lower()
    if any(hint in text for hint in _NOT_RANGE_HINTS):
        return False
    return any(hint in text for hint in _RANGE_ERROR_HINTS)


def decode_log(log_entry) -> ChainEvent:
    return ChainEvent(
        tx_hash=log_entry["transactionHash"].to_0x_hex(),
        log_index=log_entry["logIndex"],
        name=EVENT_NAME_BY_TOPIC[log_entry["topics"][0].to_0x_hex()],
        wallet=Web3.to_checksum_address(log_entry["topics"][1][-20:]),
        amount=int.from_bytes(log_entry["data"], "big"),
    )
