"""Send broadcasts in order, and hold them while the broker cannot be reached."""

import asyncio
import sys
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastapi_websocket_pubsub.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from broadcaster import Broadcast

    from fastapi_websocket_pubsub.event_notifier import TopicList

logger = get_logger("EventBroadcaster")

# What the drivers and permit-broadcaster raise for a lost connection, besides OSError. The drivers
# are optional, and permit-broadcaster 0.2.7 has no such error.
_TRANSPORT_ERRORS = {
    "aiokafka.errors": ("KafkaTimeoutError",),
    "asyncio_redis.exceptions": ("NotConnectedError", "TimeoutError"),
    "asyncpg.exceptions": (
        "InterfaceError",
        "OperatorInterventionError",
        "PostgresConnectionError",
        "TooManyConnectionsError",
    ),
    "broadcaster": ("BroadcastDisconnected",),
    "redis.exceptions": ("ConnectionError", "TimeoutError"),
}


def is_transport_error(error: Exception) -> bool:
    """Tell a lost, refused or silent connection from a message that the broker refuses."""
    # aiokafka marks the errors that may pass, such as a partition without a leader.
    if isinstance(error, OSError) or getattr(error, "retriable", False):
        return True
    return any(
        isinstance(error, getattr(sys.modules[module], name, ()))
        for module, names in _TRANSPORT_ERRORS.items()
        if module in sys.modules
        for name in names
    )


@dataclass(slots=True)
class _Outgoing:
    topics: "TopicList"
    payload: str
    size: int
    # Set once it is sent, held or dropped, so its publisher stops waiting.
    settled: asyncio.Event = field(default_factory=asyncio.Event)


class BroadcastOutbox:
    """A FIFO of outgoing broadcasts, sent by one sender at a time.

    After a transport failure the outbox holds what it could not send, within its limits, and
    newer broadcasts queue behind. The owner calls `replay`, and a timer retries as well.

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
        self._queue: deque[_Outgoing] = deque()
        self._queued_bytes = 0
        self._holding = False
        self._failures = 0
        self._dropped = 0
        self._sending = asyncio.Lock()
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def is_holding(self) -> bool:
        """Whether broadcasts wait for a replay after a transport failure."""
        return self._holding

    async def send(self, topics: "TopicList", payload: str, *, wait: bool) -> None:
        """Send a broadcast after the ones before it, or hold it behind those that are held.

        Args:
            topics: Topics to name in logs.
            payload: Message for the broker.
            wait: Return once the broadcast is sent, held or dropped, or after the time limit.
        """
        outgoing = _Outgoing(topics, payload, len(payload.encode()))
        if self._holding:
            self._hold(outgoing)
            return
        self._append(outgoing)
        self._start_flush(replay=False)
        if wait:
            with suppress(TimeoutError):
                async with asyncio.timeout(self._timeout):
                    await outgoing.settled.wait()

    async def replay(self) -> None:
        """Send everything that is held, and what is queued behind it, until a failure."""
        await self._flush(replay=True)

    def _start_flush(self, *, replay: bool) -> None:
        # A task of its own: a publisher that is cancelled must not stop the others' broadcasts.
        task = asyncio.create_task(self._flush(replay=replay))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _flush(self, *, replay: bool) -> None:
        async with self._sending:
            if not self._queue or (self._holding and not replay):
                return
            try:
                async with self._connect() as connection:
                    await self._drain(connection)
            except Exception as exc:  # noqa: BLE001 - whatever failed, the queue is kept.
                self._hold_all(exc)

    async def _drain(self, connection: "Broadcast") -> None:
        sent = 0
        while self._queue:
            outgoing = self._pop_oldest()
            try:
                async with asyncio.timeout(self._timeout):
                    await connection.publish(self._channel, outgoing.payload)
                sent += 1
            except Exception as exc:
                if is_transport_error(exc):
                    self._queue.appendleft(outgoing)
                    self._queued_bytes += outgoing.size
                    raise
                logger.warning(
                    "The broker refused a broadcast on %s of %d bytes (%s). Dropped",
                    outgoing.topics,
                    outgoing.size,
                    type(exc).__name__,
                )
            outgoing.settled.set()
        # No await since the queue was seen empty, so nothing was held behind it meanwhile.
        if self._holding:
            logger.info("Sent %d held broadcasts, dropped %d", sent, self._dropped)
        self._end_episode()

    def _hold_all(self, error: Exception) -> None:
        waiting = list(self._queue)
        self._queue.clear()
        self._queued_bytes = 0
        for outgoing in waiting:
            self._hold(outgoing)
        self._failures += 1
        logger.warning(
            "Broadcasting failed (%s). Holding %d broadcasts, dropped %d",
            type(error).__name__,
            len(self._queue),
            self._dropped,
        )
        if self._queue:
            self._holding = True
            self._schedule_replay()
        else:
            self._end_episode()

    def _hold(self, outgoing: _Outgoing) -> None:
        outgoing.settled.set()
        dropped = 0
        if self._max_entries <= 0 or outgoing.size > self._max_bytes:
            dropped = 1
        else:
            while (
                len(self._queue) >= self._max_entries
                or self._queued_bytes + outgoing.size > self._max_bytes
            ):
                self._pop_oldest()
                dropped += 1
            self._append(outgoing)
        if dropped and self._holding and not self._dropped:
            logger.warning("Dropping broadcasts that do not fit in the buffer, oldest first")
        self._dropped += dropped

    def _append(self, outgoing: _Outgoing) -> None:
        self._queue.append(outgoing)
        self._queued_bytes += outgoing.size

    def _pop_oldest(self) -> _Outgoing:
        outgoing = self._queue.popleft()
        self._queued_bytes -= outgoing.size
        return outgoing

    def _end_episode(self) -> None:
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
            self._start_flush(replay=True)
        else:
            self._schedule_replay()
