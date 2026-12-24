import asyncio
from collections import deque
from collections.abc import Coroutine, Iterable
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from typing import NamedTuple

from fastapi_websocket_rpc import RpcChannel, RpcChannelClosedException
from pydantic import TypeAdapter
from pydantic_core import from_json
from typing_extensions import override

from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_pubsub.event_notifier import (
    MAX_NAME_LOGGED,
    EventNotifier,
    SubscriberId,
    Subscription,
    TopicLimits,
)
from fastapi_websocket_pubsub.logger import describe_error, get_logger

# Enough to keep a distant peer busy, and a fixed number of tasks for one that is stuck.
MAX_IN_FLIGHT = 32
# A peer that stopped reading can also block the close frame.
CLOSE_TIMEOUT = 10.0
# "Try again later": the peer lost events, so it should connect again and catch up.
TRY_AGAIN_LATER = 1013

# What a queued message takes in memory besides its topic and data.
MESSAGE_OVERHEAD_BYTES = 1024

EVENT_DATA = TypeAdapter[object](object)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeliveryLimits:
    """How far an RPC peer may fall behind before its connection is closed. None is no limit.

    Attributes:
        reply_timeout: Seconds without any acknowledgement while messages are pending. Each
            acknowledgement starts the time again, so a peer may take longer for a burst.
        max_pending: Messages the peer has not acknowledged.
        max_pending_bytes: Size of those messages: the data as compact JSON, the topic and
            1 KiB for each message. A peer with nothing pending always gets one message, whatever
            its size.
    """

    reply_timeout: float | None = 60.0
    max_pending: int | None = None
    max_pending_bytes: int | None = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("reply_timeout", "max_pending", "max_pending_bytes"):
            limit = getattr(self, name)
            if limit is not None and limit <= 0:
                msg = f"{name} must be positive, or None for no limit"
                raise ValueError(msg)


class PendingDeliveries(NamedTuple):
    """What a peer has not acknowledged yet.

    Attributes:
        messages: Messages queued or sent.
        size: Bytes they count towards max_pending_bytes.
        silent_seconds: Time since the last acknowledgement, or since the first message.
    """

    messages: int
    size: int
    silent_seconds: float


class _Message(NamedTuple):
    subscription: Subscription
    data: object
    size: int
    # The context variables of the publisher, for an override of `deliver`.
    context: Context


@dataclass(eq=False, slots=True)
class _Peer:
    """Deliveries of one connection, kept only while messages are pending or it is closing."""

    channel: RpcChannel
    # Whoever publishes may close the peer, whose hooks must not see the publisher's variables.
    context: Context
    silent_since: float
    queue: deque[_Message] = field(default_factory=deque)
    messages: int = 0
    size: int = 0
    workers: set[asyncio.Task[None]] = field(default_factory=set)
    subscribers: set[SubscriberId] = field(default_factory=set)
    timer: asyncio.TimerHandle | None = None
    closing: bool = False


class WebSocketRpcEventNotifier(EventNotifier):
    """Default notifier for WebSocket RPC endpoints, which isolates each peer.

    An event is handed to every subscribed peer without waiting for its acknowledgement.
    Callbacks of this server are awaited. Messages start on their way to a peer in publish
    order. A peer past one of the limits is closed with status 1013 and unsubscribed.

    Up to 32 deliveries to a peer run at once. An override of `deliver` that awaits something
    before it calls this class can change their order.

    Args:
        limits: How far a peer may fall behind. The defaults of DeliveryLimits when None.
        topic_limits: What a peer may subscribe to and name. The defaults of TopicLimits when
            None.
    """

    def __init__(
        self, limits: DeliveryLimits | None = None, *, topic_limits: TopicLimits | None = None
    ) -> None:
        super().__init__(topic_limits=topic_limits)
        self.limits = limits or DeliveryLimits()
        self._peers: dict[RpcChannel, _Peer] = {}
        # The event loop keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[None]] = set()

    def pending(self, channel: RpcChannel) -> PendingDeliveries:
        """Get what the peer on this connection has not acknowledged yet."""
        peer = self._peers.get(channel)
        if peer is None or not peer.messages:
            return PendingDeliveries(0, 0, 0.0)
        silent = asyncio.get_running_loop().time() - peer.silent_since
        return PendingDeliveries(peer.messages, peer.size, silent)

    def undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
        """Observe the messages that a peer never acknowledged. Override it to count or log them.

        It runs once for a connection that ended, or that is closed for falling behind, with
        messages pending. It sees the context variables of the call that subscribed that peer,
        not those of a publisher. The default does nothing.

        Args:
            channel: The connection of that peer.
            pending: What the peer had not acknowledged. It may have received some of it. A
                message that went past a limit, and those published later, are not in it.
        """

    @override
    async def forget(self, subscriber_id: SubscriberId, channel: RpcChannel | None = None) -> None:
        """Remove a subscriber that left, with the messages still queued for it.

        Unsubscribe hooks run even when the subscriber held no topic.

        Args:
            subscriber_id: The subscriber that left.
            channel: Remove only what this connection subscribed. A peer that connected again
                under the same ID before its old connection ended keeps its new subscriptions.
        """
        if channel is None:
            peers = list(self._peers.values())
        else:
            peers = [self._peers[channel]] if channel in self._peers else []
        for peer in peers:
            if peer.channel.isClosed():
                self._close(peer, "the connection was lost")
            else:
                self._discard_queued(peer, subscriber_id)
        await super().forget(subscriber_id, channel)

    @override
    async def _dispatch(self, receivers: Iterable[Subscription], data: object) -> None:
        local, remote = [], []
        for subscription in receivers:
            (local if subscription.channel is None else remote).append(subscription)
        if remote:
            self._hand_over(remote, data)
        await super()._dispatch(local, data)
        if not local:
            # Nothing above waited. Code that publishes in a loop must let the peers be served.
            await asyncio.sleep(0)

    def _hand_over(self, subscriptions: list[Subscription], data: object) -> None:
        """Queue one event for the peers, encoded once for all of them."""
        try:
            encoded = EVENT_DATA.dump_json(data)
            # The caller may change its object while the event waits in a queue.
            snapshot = from_json(encoded)
        except Exception as exc:  # noqa: BLE001 - serializers of application types may raise.
            topics = sorted({subscription.topic for subscription in subscriptions})
            get_logger("EventNotifier").error(
                f"An event on {str(topics)[:MAX_NAME_LOGGED]} was not sent to peers "
                f"({type(exc).__name__})"
            )
            return
        for subscription in subscriptions:
            if subscription.channel is not None and not subscription.channel.isClosed():
                size = MESSAGE_OVERHEAD_BYTES + len(subscription.topic) + len(encoded)
                message = _Message(subscription, snapshot, size, copy_context())
                self._enqueue(subscription.channel, message)

    def _enqueue(self, channel: RpcChannel, message: _Message) -> None:
        loop = asyncio.get_running_loop()
        peer = self._peers.get(channel)
        if peer is None:
            peer = self._peers[channel] = _Peer(
                channel, message.subscription.context, silent_since=loop.time()
            )
            if self.limits.reply_timeout is not None:
                peer.timer = loop.call_later(self.limits.reply_timeout, self._check_silence, peer)
        if peer.closing:
            return
        max_pending, max_bytes = self.limits.max_pending, self.limits.max_pending_bytes
        if max_pending is not None and peer.messages >= max_pending:
            self._close_slow(peer, "too many messages to acknowledge")
            return
        if max_bytes is not None and peer.messages and peer.size + message.size > max_bytes:
            self._close_slow(peer, "too much data to acknowledge")
            return
        peer.subscribers.add(message.subscription.subscriber_id)
        peer.queue.append(message)
        peer.messages += 1
        peer.size += message.size
        if len(peer.workers) < MAX_IN_FLIGHT:
            self._send_next(peer)

    def _send_next(self, peer: _Peer) -> None:
        message = peer.queue.popleft()
        peer.workers.add(self._spawn(self._send_queued(peer, message), message.context))

    async def _send_queued(self, peer: _Peer, message: _Message) -> None:
        """Deliver a message, then start the delivery of the next one in the queue."""
        worker = asyncio.current_task()
        try:
            await self._send(peer, message)
        finally:
            # Not in a done callback: a message queued before it ran would find no worker.
            if worker is not None:
                peer.workers.discard(worker)
        if peer.queue:
            self._send_next(peer)

    async def _send(self, peer: _Peer, message: _Message) -> None:
        try:
            await run_callback(self.deliver, message.subscription, message.data)
        except TimeoutError:
            self._close_slow(peer, "no acknowledgement in time")
        except Exception as exc:  # noqa: BLE001 - arbitrary callback errors must be isolated.
            if peer.closing:
                return
            if peer.channel.isClosed() or isinstance(exc, RpcChannelClosedException):
                self._close(peer, "the connection was lost")
                return
            get_logger("EventNotifier").warning(
                f"Delivery to peer {peer.channel.id} failed {describe_error(exc, self.deliver)}"
            )
            self._settle(peer, message)
        else:
            peer.silent_since = asyncio.get_running_loop().time()
            self._settle(peer, message)

    def _settle(self, peer: _Peer, message: _Message) -> None:
        """Take a message that needs no more work off the counts."""
        if peer.closing:
            return
        peer.messages -= 1
        peer.size -= message.size
        if not peer.messages:
            self._drop_record(peer)

    def _drop_record(self, peer: _Peer) -> None:
        if peer.timer is not None:
            peer.timer.cancel()
        self._peers.pop(peer.channel, None)

    def _discard_queued(self, peer: _Peer, subscriber_id: SubscriberId) -> None:
        queued, peer.queue = peer.queue, deque()
        for message in queued:
            if message.subscription.subscriber_id == subscriber_id:
                self._settle(peer, message)
            else:
                peer.queue.append(message)

    def _check_silence(self, peer: _Peer) -> None:
        timeout = self.limits.reply_timeout
        if timeout is None:
            return
        loop = asyncio.get_running_loop()
        left = peer.silent_since + timeout - loop.time()
        if left > 0:
            peer.timer = loop.call_later(left, self._check_silence, peer)
        elif peer.channel.isClosed():
            self._close(peer, "the connection was lost")
        else:
            self._close_slow(peer, f"no acknowledgement for {timeout:g} seconds")

    def _close_slow(self, peer: _Peer, reason: str) -> None:
        if peer.closing:
            return
        pending = self.pending(peer.channel)
        get_logger("EventNotifier").warning(
            f"Closing peer {peer.channel.id}: {reason} ({pending.messages} messages and "
            f"{pending.size} bytes pending, silent for {pending.silent_seconds:.1f} seconds)"
        )
        self._close(peer, reason)

    def _close(self, peer: _Peer, reason: str) -> None:
        """Stop all deliveries to a peer and end its connection."""
        if peer.closing:
            return
        pending = self.pending(peer.channel)
        peer.closing = True
        peer.queue.clear()
        peer.messages = peer.size = 0
        for worker in peer.workers:
            # The delivery that found the connection gone ends by itself.
            if worker is not asyncio.current_task():
                worker.cancel()
        peer.context.run(self._report_undelivered, peer.channel, pending)
        if peer.channel.isClosed():
            # The endpoint is unsubscribing it already.
            self._drop_record(peer)
        else:
            self._spawn(self._disconnect(peer, reason), peer.context)

    def _report_undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
        get_logger("EventNotifier").debug(
            f"Peer {channel.id} did not acknowledge {pending.messages} messages"
        )
        try:
            self.undelivered(channel, pending)
        except Exception as exc:  # noqa: BLE001 - an override may raise anything.
            get_logger("EventNotifier").error(
                f"Observing undelivered messages failed {describe_error(exc, self.undelivered)}"
            )

    async def _disconnect(self, peer: _Peer, reason: str) -> None:
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await peer.channel.close(TRY_AGAIN_LATER, reason)
        except Exception as exc:  # noqa: BLE001 - the peer is unsubscribed either way.
            get_logger("EventNotifier").debug(
                f"Closing peer {peer.channel.id} failed ({type(exc).__name__})"
            )
        # The endpoint does this when its connection ends, which a failed close may delay.
        try:
            for subscriber_id in filter(self.topics_of, peer.subscribers):
                try:
                    await self.forget(subscriber_id, peer.channel)
                except Exception as exc:  # noqa: BLE001 - unsubscribe hooks may raise anything.
                    get_logger("EventNotifier").error(
                        f"Unsubscribe hook failed {describe_error(exc, self.forget)}"
                    )
        finally:
            self._drop_record(peer)

    def _spawn(
        self, coroutine: Coroutine[None, None, None], context: Context | None = None
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine, context=context)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
