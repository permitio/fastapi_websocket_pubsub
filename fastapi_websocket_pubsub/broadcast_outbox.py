"""Send broadcasts in order, and hold them while the broker cannot be reached."""

import asyncio
import sys
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastapi_websocket_pubsub.logger import describe_outage, get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from broadcaster import Broadcast

    from fastapi_websocket_pubsub.event_notifier import TopicList

# What the drivers raise, besides OSError, for a lost connection or a server that cannot take
# any message now, such as a standby after a failover. The drivers are optional.
_TRANSPORT_ERRORS = {
    "_pulsar": (
        "BrokerMetadataError",
        "BrokerPersistenceError",
        "ConnectError",
        "NotConnected",
        "ReadError",
        "ServiceUnitNotReady",
        "Timeout",
        "TooManyLookupRequestException",
    ),
    "aiokafka.errors": ("KafkaTimeoutError",),
    "asyncpg.exceptions": (
        "InsufficientResourcesError",
        "InterfaceError",
        "OperatorInterventionError",
        "PostgresConnectionError",
        "ReadOnlySQLTransactionError",
    ),
    "redis.exceptions": ("ConnectionError", "TimeoutError"),
}


def is_transport_error(error: Exception) -> bool:
    """Tell a broker that takes no message now from one that refuses this message."""
    # aiokafka marks the errors that may pass, such as a partition without a leader.
    if isinstance(error, OSError) or getattr(error, "retriable", False):
        return True
    return any(
        isinstance(error, getattr(sys.modules[module], name))
        for module, names in _TRANSPORT_ERRORS.items()
        if module in sys.modules
        for name in names
    )


@dataclass(slots=True)
class _Outgoing:
    topics: "TopicList"
    payload: str
    size: int
    # Its publisher waits no longer than this, on the clock of the event loop.
    deadline: float
    # Set once it is sent, held or dropped, so its publisher stops waiting.
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    # Set once it is sent or dropped, so a replay is over.
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def finish(self) -> None:
        self.settled.set()
        self.done.set()


# A client chooses its topics, and the length of a topic can be why the broker refuses it.
MAX_TOPICS_LOGGED = 200
# How many times the buffer may wait for a broker that has not failed. A burst needs more
# room than an outage, because it is over sooner.
BURST_FACTOR = 4
# For a small buffer, or none: a broker that works must still get a burst.
MIN_BURST_ENTRIES = 1000
MIN_BURST_BYTES = 4 * 1024 * 1024
# What one call may take to the broker, unless a single broadcast is larger.
MAX_BATCH_ENTRIES = 500
MAX_BATCH_BYTES = 1024 * 1024


class BroadcastOutbox:
    """A FIFO of outgoing broadcasts, sent by one task.

    After a transport failure, or when its owner calls `hold`, the outbox holds what it could not
    send, within its limits, and newer broadcasts queue behind. The owner calls `replay`, and a
    timer retries as well. The limits also apply to broadcasts that a slow broker keeps waiting
    for longer than the timeout. Before that, at most 4 times the limits wait, or 1,000
    broadcasts and 4 MiB if that is more.

    Args:
        channel: Broker channel to publish on.
        connect: Opens a connection to the broker as a context.
        may_replay: Whether the timer may replay now.
        backoff: Seconds to wait after a number of failures in a row.
        timeout: Seconds one publish may take, and the longest a publisher waits.
        max_entries: Broadcasts to hold. 0 holds none.
        max_bytes: Bytes of payload to hold. 0 holds none.
    """

    def __init__(
        self,
        channel: str,
        connect: "Callable[[], AbstractAsyncContextManager[Broadcast]]",
        *,
        may_replay: "Callable[[], bool]",
        backoff: "Callable[[int], float]",
        timeout: float,
        max_entries: int,
        max_bytes: int,
    ) -> None:
        self._channel = channel
        self._connect = connect
        self._may_replay = may_replay
        self._backoff = backoff
        self._timeout = timeout
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._burst_entries = max(BURST_FACTOR * max_entries, MIN_BURST_ENTRIES)
        self._burst_bytes = max(BURST_FACTOR * max_bytes, MIN_BURST_BYTES)
        self._queue: deque[_Outgoing] = deque()
        self._queued_bytes = 0
        # The last one queued, until the queue is sent.
        self._newest: _Outgoing | None = None
        self._holding = False
        # Holding at the owner's request: a running sender stops after its current call.
        self._paused = False
        self._failures = 0
        self._dropped = 0
        # Follows what a call sends. Halved when one fails, to stay within the timeout.
        self._batch_entries = MAX_BATCH_ENTRIES
        self._sender: asyncio.Task[None] | None = None
        self._timer: asyncio.TimerHandle | None = None

    @property
    def is_holding(self) -> bool:
        """Whether broadcasts wait for a replay."""
        return self._holding

    def hold(self) -> None:
        """Hold every broadcast from now on until a replay. Without a buffer this does nothing."""
        if self._max_entries > 0 and self._max_bytes > 0:
            self._holding = self._paused = True
            self._hold_queue()
            self._schedule_replay()

    async def send(self, topics: "TopicList", payload: str, *, wait: bool) -> None:
        """Send a broadcast after the ones before it, or hold it behind those that are held.

        Args:
            topics: Topics to name in logs.
            payload: Message for the broker.
            wait: Return once the broadcast is sent, held or dropped, or after the time limit.
        """
        deadline = asyncio.get_running_loop().time() + self._timeout
        outgoing = _Outgoing(topics, payload, len(payload.encode()), deadline)
        if self._holding:
            self._hold(outgoing)
            return
        self._append(outgoing)
        self._limit_waiting()
        self._start_sender()
        if wait:
            with suppress(TimeoutError):
                async with asyncio.timeout_at(deadline):
                    await outgoing.settled.wait()

    async def replay(self) -> None:
        """Send what is held, and return once that is sent or dropped, or after a failure.

        What is queued behind it meanwhile is sent after it, in the background.
        """
        self._paused = False
        if self._newest is None or self._newest.done.is_set():
            self._end_episode()
            return
        done = asyncio.create_task(self._newest.done.wait())
        try:
            # A sender that runs already may be stuck on a connection from before the outage.
            if self._sender is not None:
                await asyncio.wait({done, self._sender}, return_when=asyncio.FIRST_COMPLETED)
            if self._queue and not done.done():
                await asyncio.wait(
                    {done, self._start_sender()}, return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            done.cancel()

    async def flush(self) -> None:
        """Try to send what is held before the owner closes, for no longer than the timeout."""
        if self._holding:
            with suppress(TimeoutError):
                async with asyncio.timeout(self._timeout):
                    await self.replay()

    def _start_sender(self) -> asyncio.Task[None]:
        # A task of its own: a publisher that is cancelled must not stop the others' broadcasts.
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._send_queue())
        return self._sender

    async def _send_queue(self) -> None:
        # Closing a connection takes time, in which more may be queued.
        while self._queue and not self._paused:
            try:
                async with self._connect() as connection:
                    await self._drain(connection)
            except Exception as exc:  # noqa: BLE001 - no connection, so the queue is kept.
                self._hold_all(exc)
            if self._holding:
                # Not sooner, because a replay needs this task to be over.
                self._schedule_replay()
                return
        self._end_episode()

    async def _drain(self, connection: "Broadcast") -> None:
        sent = 0
        # Not every broadcast_type has it.
        publish_some = getattr(connection, "publish_some", None)
        while self._queue and not self._paused:
            batch = self._pop_batch(self._batch_entries if publish_some else 1)
            try:
                async with asyncio.timeout(self._timeout):
                    if publish_some and len(batch) > 1:
                        payloads = [outgoing.payload for outgoing in batch]
                        count = await publish_some(self._channel, payloads)
                    else:
                        await connection.publish(self._channel, batch[0].payload)
                        count = 1
            except Exception as exc:  # noqa: BLE001 - what else a driver raises is a refusal.
                if is_transport_error(exc):
                    self._batch_entries = max(len(batch) // 2, 1)
                    self._put_back(batch)
                    # Before the connection closes, which takes long when it is silent.
                    self._hold_all(exc)
                    return
                if len(batch) > 1:
                    # None was sent. Alone, the first one shows whether it is the reason.
                    self._batch_entries = 1
                    self._put_back(batch)
                    continue
                get_logger("EventBroadcaster").warning(
                    f"The broker refused a broadcast on "
                    f"{str(batch[0].topics)[:MAX_TOPICS_LOGGED]} of {batch[0].size} bytes "
                    f"({type(exc).__name__}). Dropped"
                )
                batch[0].finish()
                continue
            sent += count
            for outgoing in batch[:count]:
                outgoing.finish()
            if count < len(batch):
                self._put_back(batch[count:])
                self._batch_entries = count
            self._batch_entries = min(self._batch_entries * 2, MAX_BATCH_ENTRIES)
        if self._paused:
            # A part of the last batch may be back in the queue.
            self._hold_queue()
            return
        # No await since the queue was seen empty, so nothing was held behind it meanwhile.
        if self._holding or self._dropped:
            get_logger("EventBroadcaster").info(
                f"Sent {sent} held broadcasts, dropped {self._dropped}"
            )
        self._end_episode()

    def _hold_queue(self) -> None:
        """Apply the limits to what is queued, and let its publishers go on."""
        waiting = list(self._queue)
        self._queue.clear()
        self._queued_bytes = 0
        for outgoing in waiting:
            self._hold(outgoing)

    def _hold_all(self, error: Exception) -> None:
        self._hold_queue()
        self._failures += 1
        logger = get_logger("EventBroadcaster")
        # Retries go on until the broker is back, also after the bridge was closed.
        log = logger.warning if self._failures == 1 else logger.info
        log(
            f"Broadcasting failed {describe_outage(error)}. "
            f"Holding {len(self._queue)} broadcasts, dropped {self._dropped}"
        )
        if self._queue:
            self._holding = True
        else:
            self._end_episode()

    def _hold(self, outgoing: _Outgoing) -> None:
        outgoing.settled.set()
        dropped = 0
        if self._max_entries <= 0 or outgoing.size > self._max_bytes:
            outgoing.finish()
            dropped = 1
        else:
            while (
                len(self._queue) >= self._max_entries
                or self._queued_bytes + outgoing.size > self._max_bytes
            ):
                self._pop_oldest().finish()
                dropped += 1
            self._append(outgoing)
        if dropped and self._holding and not self._dropped:
            get_logger("EventBroadcaster").warning(
                "Dropping broadcasts that do not fit in the buffer, oldest first"
            )
        self._dropped += dropped

    def _limit_waiting(self) -> None:
        """Keep a broker that is too slow, or silent, from growing the queue without limit."""
        now = asyncio.get_running_loop().time()
        # The newest one always stays, so that a broadcast larger than the buffer can be sent.
        while len(self._queue) > 1 and (
            self._is_queue_past(self._burst_entries, self._burst_bytes)
            or (
                self._queue[0].deadline <= now
                and self._is_queue_past(self._max_entries, self._max_bytes)
            )
        ):
            self._pop_oldest().finish()
            if not self._dropped:
                get_logger("EventBroadcaster").warning(
                    "The broker is too slow. Dropping broadcasts that do not fit in the buffer, "
                    "oldest first"
                )
            self._dropped += 1

    def _is_queue_past(self, entries: int, size: int) -> bool:
        return len(self._queue) > entries or self._queued_bytes > size

    def _append(self, outgoing: _Outgoing) -> None:
        self._queue.append(outgoing)
        self._newest = outgoing
        self._queued_bytes += outgoing.size

    def _pop_batch(self, entries: int) -> list[_Outgoing]:
        batch = [self._pop_oldest()]
        size = batch[0].size
        while self._queue and len(batch) < entries:
            size += self._queue[0].size
            if size > MAX_BATCH_BYTES:
                break
            batch.append(self._pop_oldest())
        return batch

    def _put_back(self, batch: list[_Outgoing]) -> None:
        self._queue.extendleft(reversed(batch))
        self._queued_bytes += sum(outgoing.size for outgoing in batch)

    def _pop_oldest(self) -> _Outgoing:
        outgoing = self._queue.popleft()
        self._queued_bytes -= outgoing.size
        return outgoing

    def _end_episode(self) -> None:
        if self._paused:
            # The owner asked to hold again meanwhile, and the timer runs.
            return
        self._newest = None
        self._holding = False
        self._failures = 0
        self._dropped = 0
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule_replay(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        delay = self._backoff(self._failures)
        self._timer = asyncio.get_running_loop().call_later(delay, self._replay_or_wait)

    def _replay_or_wait(self) -> None:
        if self._may_replay():
            self._paused = False
            self._start_sender()
        else:
            self._schedule_replay()
