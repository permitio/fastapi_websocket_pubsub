import asyncio
import random
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Self

from broadcaster import Broadcast
from fastapi_websocket_rpc.utils import gen_uid
from pydantic import BaseModel, ValidationError

from fastapi_websocket_pubsub.broadcast_outbox import BroadcastOutbox
from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, MAX_NAME_LOGGED, TopicList
from fastapi_websocket_pubsub.logger import describe_error, describe_outage, get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Coroutine

    from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription

NotifierId = str
HookCallback = Callable[[], Awaitable[object]]
Hooks = dict[object, HookCallback]
# A subscription that carried nothing and was lost sooner than `backoff_max` counts as a failed
# attempt. This is the least time it takes, for a bridge with a shorter backoff.
MIN_SESSION_SECONDS = 1.0
# How long the first listener waits for the backbone. A server accepts a client only after this
# wait, and clients give up a handshake after 10 seconds. They would never get in.
FIRST_ATTEMPT_SECONDS = 5.0


class BroadcastNotification(BaseModel):
    """Wire format sent over the shared broadcast channel."""

    notifier_id: NotifierId
    topics: TopicList
    data: object = None


class EventBroadcasterException(Exception):  # noqa: N818 - public API name
    """The broadcaster could not complete a lifecycle operation."""


class EventBroadcasterContextManager:
    """Acquire only the listening and sharing resources needed by this caller."""

    def __init__(
        self,
        event_broadcaster: "EventBroadcaster",
        *,
        listen: bool = True,
        share: bool = True,
    ) -> None:
        self._event_broadcaster = event_broadcaster
        self._listen = listen
        self._share = share

    async def __aenter__(self) -> Self:
        await self._event_broadcaster.connect(listen=self._listen, share=self._share)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._event_broadcaster.close(listen=self._listen, share=self._share)


class EventBroadcaster:
    """Bridge local notifications to another service through a shared channel.

    The reader survives an outage of the backbone, the service behind `broadcast_url`: it
    reconnects with exponential backoff while local subscribers and clients stay connected.
    Broadcasts that could not be sent are held and sent in order once the backbone is back. So are
    new ones from the loss of a subscription until some time after the reconnect, because other
    servers may have lost theirs too. That time is `settle_seconds`, or the longest wait between
    two attempts in this outage if that is more. A broadcast whose connection was lost before the
    backbone confirmed it may arrive twice.

    Use one bridge for a notifier and a channel, also for several endpoints. Two of them would
    take each other's events for local ones and send them again without end.

    Args:
        broadcast_url: Backend URL, including the driver scheme.
        notifier: Local notifier shared by this endpoint's subscribers.
        channel: Broker channel carrying all application topics.
        broadcast_type: Subclass of Broadcast, or any callable that takes the URL and returns a
            new Broadcast. It is called for every connection.
        is_publish_only: Skip the reader when using the default context.
        max_retries: Failed attempts in a row before the reader gives up. 0 retries forever.
        backoff_min: Longest wait after the first failed attempt, in seconds. It doubles with each
            further failure, and half of each wait is random.
        backoff_max: Upper bound of that wait, in seconds.
        operation_timeout: Seconds one connect, subscribe, publish or disconnect may take, and
            callbacks that still handle events when the last listener leaves.
        settle_seconds: Least time in seconds that a recovery waits after a reconnect before it
            sends the held broadcasts, so that other servers are subscribed again too. After an
            outage with longer waits between the attempts, it waits up to `backoff_max`.
        buffer_size: Broadcasts to hold during an outage, or for longer than `operation_timeout`
            behind a slow backbone, dropping the oldest first. 0 turns the buffer off. In a
            burst, 4 times as many may wait for the backbone, and at least 1,000.
        buffer_max_bytes: Bytes of serialized broadcasts to hold. In a burst, 4 times as many may
            wait, and at least 4 MiB. 0 turns the buffer off too, it does not mean unlimited.

    Raises:
        ValueError: No backend supports the URL.
        ImportError: The driver for the URL is not installed.
    """

    def __init__(
        self,
        broadcast_url: str,
        notifier: "EventNotifier",
        channel: str = "EventNotifier",
        broadcast_type: Callable[[str], Broadcast] | None = None,
        *,
        is_publish_only: bool = False,
        max_retries: int = 0,
        backoff_min: float = 0.5,
        backoff_max: float = 5.0,
        operation_timeout: float = 10.0,
        settle_seconds: float = 2.0,
        buffer_size: int = 10_000,
        buffer_max_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        if broadcast_type is None:
            # A URL or an installation that can never work fails here, not at each retry.
            Broadcast(broadcast_url)
        self.notifier = notifier
        self._broadcast_url = broadcast_url
        self._broadcast_type = broadcast_type or Broadcast
        self._channel = channel
        self._id = gen_uid()
        self._is_publish_only = is_publish_only
        self._max_retries = max_retries
        self._backoff_min = backoff_min
        self._backoff_max = backoff_max
        self._operation_timeout = operation_timeout
        self._settle_seconds = settle_seconds
        self._listen_count = 0
        self._share_count = 0
        # Two locks, so that a local publish does not wait for a reader that is connecting.
        self._listen_lock = asyncio.Lock()
        self._share_lock = asyncio.Lock()
        self._subscription_task: asyncio.Task[None] | None = None
        self.listening_broadcast_channel: Broadcast | None = None
        self._connected = False
        # When the subscription was lost or could not be made at first, until there is one.
        self._lost_at: float | None = None
        self._gap_count = 0
        # A lost subscription whose on_reconnect hooks have not started yet.
        self._resync_due = False
        # The on_give_up hooks run, in the reader task.
        self._giving_up = False
        # How long another server may still wait before its next attempt, in the same outage.
        self._longest_wait = 0.0
        self._settled_at = 0.0
        self._recovery: asyncio.Task[None] | None = None
        self._disconnect_run: asyncio.Task[None] | None = None
        self._disconnect_hooks: Hooks = {}
        self._reconnect_hooks: Hooks = {}
        self._give_up_hooks: Hooks = {}
        self._outbox = BroadcastOutbox(
            channel,
            self._connection,
            may_replay=self._may_replay,
            backoff=self._backoff,
            timeout=operation_timeout,
            max_entries=buffer_size,
            max_bytes=buffer_max_bytes,
        )
        # The event loop keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[None]] = set()
        # Events that the current reader took from the backbone and that are still handled.
        self._deliveries: set[asyncio.Task[None]] = set()
        # Readers inside `receive_broadcast`. One that is stopped there has a time limit set, and
        # ends after that event.
        self._receiving: dict[asyncio.Task[object] | None, asyncio.TimerHandle | None] = {}

    @property
    def id(self) -> NotifierId:
        """Identity of this bridge on the channel, used to skip its own broadcasts."""
        return self._id

    @property
    def channel(self) -> str:
        """Broker channel carrying all application topics."""
        return self._channel

    @property
    def is_publish_only(self) -> bool:
        """Whether the default context skips the reader."""
        return self._is_publish_only

    @property
    def is_connected(self) -> bool:
        """Whether the reader is subscribed, so messages from other servers arrive."""
        return self._reader_is_running() and self._connected

    @property
    def in_gap(self) -> bool:
        """Whether the reader lost its subscription, or got none at first, and is still trying.

        False without a reader, during its first attempt, and after the reader gave up.
        `on_reconnect` follows such a gap, unless the reader stops or gives up first.
        """
        return self._reader_is_running() and self._lost_at is not None

    @property
    def gap_count(self) -> int:
        """How many gaps there were, to tell one from the next."""
        return self._gap_count

    @property
    def is_healthy(self) -> bool:
        """Whether every listener has a running reader, for a liveness or readiness check.

        A reader that is reconnecting is healthy. One that gave up is not. A bridge without
        listeners needs no reader.
        """
        return not self._listen_count or self._reader_is_running()

    def on_disconnect(self, callback: HookCallback) -> Callable[[], None]:
        """Run a callback when the subscription to the backbone is lost.

        It also runs when the first attempt to subscribe failed or outlasted
        `operation_timeout` or 5 seconds, because clients are served from then on.

        A connection lost again before the `on_reconnect` hooks started belongs to the same outage
        and does not run it again, so the two come in pairs. `gap_count` counts both. Hooks
        run in the background, one after the other, and the `on_reconnect` or `on_give_up` hooks
        of the outage wait until they ended.

        Returns:
            A function that removes the callback.
        """
        return self._register(self._disconnect_hooks, callback)

    def on_reconnect(self, callback: HookCallback) -> Callable[[], None]:
        """Run a callback after an outage, once the held broadcasts were sent.

        It runs once for an outage, also when the connection was lost several times before the
        backbone settled. A connection lost while the callbacks run is a new outage.

        Messages from other servers were missed during the outage, so this is the place to bring
        subscribers up to date. It does not run for a first connection that succeeds at once. The
        reader keeps reading meanwhile, and keeps running even if the callback disconnects every
        client.

        Returns:
            A function that removes the callback.
        """
        return self._register(self._reconnect_hooks, callback)

    def on_give_up(self, callback: HookCallback) -> Callable[[], None]:
        """Run a callback when `max_retries` attempts in a row failed, before the reader ends.

        The reader task ends once the callbacks returned, so a callback may wait, for example to
        space out the restarts of a server. It keeps running even if it disconnects every client.

        Returns:
            A function that removes the callback.
        """
        return self._register(self._give_up_hooks, callback)

    @staticmethod
    def _register(hooks: Hooks, callback: HookCallback) -> Callable[[], None]:
        key = object()
        hooks[key] = callback

        def remove() -> None:
            hooks.pop(key, None)

        return remove

    @staticmethod
    async def _run_hooks(hooks: Hooks) -> None:
        for hook in list(hooks.values()):
            try:
                await run_callback(hook)
            except Exception as exc:  # noqa: BLE001 - one failing hook must not stop the others.
                get_logger("EventBroadcaster").error(
                    f"Broadcaster hook failed {describe_error(exc, hook)}"
                )

    def _spawn(self, coroutine: "Coroutine[object, object, None]") -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _broadcast(self, subscription: "Subscription", data: object) -> None:
        note = BroadcastNotification(notifier_id=self._id, topics=[subscription.topic], data=data)
        try:
            await run_callback(self.send_broadcast, note)
        except Exception as exc:  # noqa: BLE001 - an override or a serializer may raise.
            get_logger("EventBroadcaster").error(
                f"An event on {subscription.topic[:MAX_NAME_LOGGED]!r} was not sent to other "
                f"servers {describe_error(exc, self.send_broadcast)}"
            )

    async def send_broadcast(self, notification: BroadcastNotification) -> None:
        """Send one local notification to the other servers. Override to filter or observe.

        Return once it is sent, or held for a replay. Sending never waits longer than
        `operation_timeout`, and not at all while the reader is reconnecting or settling.
        """
        await self._outbox.send(
            notification.topics,
            notification.model_dump_json(),
            wait=not self._reader_is_offline(),
        )

    async def receive_broadcast(self, notification: BroadcastNotification) -> None:
        """Deliver one notification from another server locally. Override to filter or observe.

        The reader awaits each call before it reads on, so an override that awaits keeps the order
        of arrival, and a slow one holds up the messages behind it. The delivery itself runs in a
        task: callbacks of this server may still run when this method returns.
        """
        # Tasks start in the order they are created. The notifier hands an event over to the
        # clients before it awaits anything, so clients get events in this order.
        delivery = self._spawn(self._deliver(notification))
        deliveries = self._deliveries
        deliveries.add(delivery)
        delivery.add_done_callback(deliveries.discard)

    async def _deliver(self, note: BroadcastNotification) -> None:
        try:
            await run_callback(self.notifier.notify, note.topics, note.data, notifier_id=self._id)
        except Exception as exc:  # noqa: BLE001 - a notifier subclass may raise anything.
            get_logger("EventBroadcaster").error(
                f"Delivering a broadcast on {str(note.topics)[:MAX_NAME_LOGGED]} failed "
                f"{describe_error(exc, self.notifier.notify)}"
            )

    def _reader_is_running(self) -> bool:
        return self._subscription_task is not None and not self._subscription_task.done()

    def _reader_is_offline(self) -> bool:
        return self._reader_is_running() and not self._connected

    def _may_replay(self) -> bool:
        # A reader that is offline or settling replays after its recovery.
        settled = asyncio.get_running_loop().time() >= self._settled_at
        return settled and not self._reader_is_offline()

    async def connect(self, *, listen: bool = True, share: bool = True) -> None:
        """Acquire a reader and/or outbound subscription, shared across nested callers.

        The first listener waits for the first attempt to reach the backbone, at most
        `operation_timeout` and never more than 5 seconds. A failed attempt does not raise: the
        reader keeps trying in the background.
        """
        if listen:
            await self._acquire_reader()
        if share:
            try:
                await self._acquire_sharing()
            except BaseException:
                if listen:
                    await self._release_reader()
                raise

    async def close(self, *, listen: bool = True, share: bool = True) -> None:
        """Release a matching acquisition, stopping resources when the last caller leaves.

        The last listener stops the reader. It then waits for the callbacks of this server that
        still handle events of other servers, and cancels them after `operation_timeout`. Do not
        call it from such a callback, which would wait for itself. If nobody shares any more, it
        then tries to send the broadcasts that are held, for at most `operation_timeout`.
        """
        try:
            if share:
                await self._release_sharing()
        finally:
            if listen:
                await self._release_reader()
                if not self._listen_count and not self._share_count:
                    await self._outbox.flush()

    async def _acquire_reader(self) -> None:
        async with self._listen_lock:
            self._listen_count += 1
            try:
                await self.start_reader_task()
            except BaseException:
                self._listen_count -= 1
                self._stop_idle_reader()
                raise

    async def _release_reader(self) -> None:
        if not self._listen_count:
            return
        self._listen_count -= 1
        # Closing the connection to a silent backbone takes time. A new listener does not wait for
        # it, so this takes no lock.
        reader = self._stop_idle_reader()
        if reader is not None:
            await asyncio.wait({reader})

    async def _acquire_sharing(self) -> None:
        async with self._share_lock:
            if not self._share_count:
                try:
                    await self.notifier.subscribe(self._id, ALL_TOPICS, self._broadcast)
                except BaseException:
                    # A subscribe hook failed or was cancelled after the notifier subscribed.
                    await self.notifier.unsubscribe(self._id)
                    raise
            self._share_count += 1

    async def _release_sharing(self) -> None:
        if not self._share_count:
            return
        self._share_count -= 1
        async with self._share_lock:
            if not self._share_count:
                await self.notifier.unsubscribe(self._id)

    def get_context(
        self, *, listen: bool = True, share: bool = True
    ) -> EventBroadcasterContextManager:
        """Return a context that releases the requested resources on exit."""
        return EventBroadcasterContextManager(self, listen=listen, share=share)

    def get_listening_context(self) -> EventBroadcasterContextManager:
        """Listen for messages without sharing local notifications."""
        return self.get_context(share=False)

    def get_sharing_context(self) -> EventBroadcasterContextManager:
        """Share local messages without starting a reader."""
        return self.get_context(listen=False)

    async def __aenter__(self) -> Self:
        await self.connect(listen=not self._is_publish_only)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close(listen=not self._is_publish_only)

    async def start_reader_task(self) -> asyncio.Task[None]:
        """Start the reader unless it runs, and give its first attempt time to succeed or fail.

        It returns after `operation_timeout` or 5 seconds at the latest, and the attempt goes on.

        Raises:
            Exception: What a custom broadcast_type raises for the URL.
        """
        if self._subscription_task is not None and not self._subscription_task.done():
            return self._subscription_task
        # A URL that a custom type can never use fails here instead of being retried.
        self._broadcast_type(self._broadcast_url)
        if self._resync_due:
            # The reader before this one gave up in a gap, which this one may end.
            self._outbox.hold()
        attempted = asyncio.Event()
        reader = self._subscription_task = self._spawn(self._run_reader(attempted))
        # Connecting, subscribing and closing after a failure may take that long each.
        try:
            async with asyncio.timeout(min(self._operation_timeout, FIRST_ATTEMPT_SECONDS)):
                await attempted.wait()
        except TimeoutError:
            if self._subscription_task is reader:
                self._note_never_subscribed()
        return reader

    def _stop_idle_reader(self) -> asyncio.Task[None] | None:
        """Stop the reader if nobody needs it, and return it. It then closes its connection."""
        # The hooks may disconnect the last client. The reader stays until they are over.
        if self._listen_count or self._recovery is not None or self._giving_up:
            return None
        task = self._forget_reader()
        if task is None:
            return None
        if task in self._receiving:
            loop = asyncio.get_running_loop()
            self._receiving[task] = loop.call_later(self._operation_timeout, task.cancel)
        else:
            task.cancel()
        return task

    def _forget_reader(self) -> asyncio.Task[None] | None:
        self._connected = self._resync_due = False
        self._lost_at = None
        self._longest_wait = 0.0
        task, self._subscription_task = self._subscription_task, None
        return task

    def get_reader_task(self) -> asyncio.Task[None] | None:
        """Get the shared reader task, if one was started."""
        return self._subscription_task

    async def wait_until_done(self) -> None:
        """Wait until the current reader gave up or was stopped.

        Cancelling the caller does not stop the reader, and stopping the reader does not cancel
        the caller.
        """
        if self._subscription_task is not None:
            await asyncio.wait({self._subscription_task})

    async def _run_reader(self, attempted: asyncio.Event) -> None:
        """Read until cancelled, or until `max_retries` attempts in a row failed."""
        failures = 0
        # A reader that was stopped may still be ending, and waits only for its own deliveries.
        deliveries: set[asyncio.Task[None]] = set()
        self._deliveries = deliveries
        try:
            while True:
                failures = 0 if await self._read_session(attempted) else failures + 1
                self._note_never_subscribed()
                attempted.set()
                if self._max_retries and failures >= self._max_retries:
                    get_logger("EventBroadcaster").error(
                        f"Broadcast reader gave up after {failures} failed attempts. "
                        "Events of other servers no longer arrive"
                    )
                    await self._give_up()
                    return
                # Waits are random, so another server may be one attempt ahead of this one.
                self._longest_wait = max(self._longest_wait, self._longest_backoff(failures + 1))
                wait = self._backoff(failures)
                get_logger("EventBroadcaster").info(
                    f"Connecting to the broker again in {wait:.1f}s"
                )
                await asyncio.sleep(wait)
        except asyncio.CancelledError:
            await self._finish_deliveries(deliveries)
            raise
        finally:
            attempted.set()

    async def _finish_deliveries(self, deliveries: set[asyncio.Task[None]]) -> None:
        """Let callbacks end in time, then cancel those that still run."""
        try:
            async with asyncio.timeout(self._operation_timeout):
                if deliveries:
                    await asyncio.wait(deliveries)
        except TimeoutError:
            get_logger("EventBroadcaster").warning(
                f"Cancelling callbacks of {len(deliveries)} events that still ran "
                f"{self._operation_timeout:g} seconds after the last listener left"
            )
        finally:
            for delivery in deliveries:
                delivery.cancel()
        if deliveries:
            # A callback may ignore that it was cancelled.
            await asyncio.wait(deliveries, timeout=self._operation_timeout)

    async def _give_up(self) -> None:
        self._giving_up = True
        try:
            await self._disconnect_hooks_done()
            await self._run_hooks(self._give_up_hooks)
        finally:
            self._giving_up = False
        if not self._listen_count:
            self._forget_reader()

    async def _read_session(self, attempted: asyncio.Event) -> bool:
        """Subscribe once and read until the connection ends. Return whether the session held."""
        loop = asyncio.get_running_loop()
        subscribed = received = held = False
        try:
            async with (
                self._connection() as channel,
                asyncio.timeout(self._operation_timeout) as limit,
                channel.subscribe(channel=self._channel) as subscriber,
            ):
                limit.reschedule(None)
                subscribed = True
                subscribed_at = loop.time()
                self._note_subscribed(channel)
                attempted.set()
                cause = "(connection closed)"
                try:
                    async for event in subscriber:
                        received = True
                        await self._receive(event.message)
                except Exception as exc:  # noqa: BLE001 - any backend error ends the session.
                    cause = describe_outage(exc)
                finally:
                    # Unsubscribing over a connection that went silent must not block either.
                    limit.reschedule(loop.time() + self._operation_timeout)
                    # A reader that was stopped may end after the next one subscribed.
                    if self.listening_broadcast_channel is channel:
                        self.listening_broadcast_channel = None
                        self._connected = False
                self._note_lost(cause)
                # Taken before the connection is closed, which may take as long as a session.
                lasted = loop.time() - subscribed_at
                held = received or lasted >= max(self._backoff_max, MIN_SESSION_SECONDS)
        except Exception as exc:  # noqa: BLE001 - every failure is a failed attempt.
            if subscribed:
                get_logger("EventBroadcaster").debug(
                    f"Ending a broadcast subscription failed {describe_outage(exc)}"
                )
            else:
                get_logger("EventBroadcaster").warning(
                    f"Broadcast connection failed {describe_outage(exc)}"
                )
        return held

    def _note_subscribed(self, channel: Broadcast) -> None:
        self.listening_broadcast_channel = channel
        self._connected = True
        now = asyncio.get_running_loop().time()
        gap = ""
        if self._lost_at is not None:
            gap = f" again after {now - self._lost_at:.1f}s without a subscription"
        self._lost_at = None
        self._settled_at = now + max(self._settle_seconds, self._longest_wait)
        get_logger("EventBroadcaster").info(f"Broadcast reader subscribed{gap}")
        if (self._resync_due or self._outbox.is_holding) and self._recovery is None:
            self._recovery = self._spawn(self._recover())

    def _note_never_subscribed(self) -> None:
        """Start an outage if the reader is not subscribed and none was noted.

        Listeners are served from now on, and miss the events of other servers.
        """
        if self._lost_at is None:
            self._start_gap()

    def _note_lost(self, cause: str) -> None:
        get_logger("EventBroadcaster").warning(f"Broadcast connection lost {cause}. Reconnecting")
        self._start_gap()

    def _start_gap(self) -> None:
        self._lost_at = asyncio.get_running_loop().time()
        self._gap_count += 1
        self._outbox.hold()
        if not self._resync_due:
            self._resync_due = True
            self._disconnect_run = self._spawn(self._run_hooks(self._disconnect_hooks))

    async def _disconnect_hooks_done(self) -> None:
        if self._disconnect_run is not None:
            await asyncio.wait({self._disconnect_run})

    async def _recover(self) -> None:
        """Replay and run the reconnect hooks, once more if another gap came meanwhile."""
        try:
            await self._replay_and_resync()
        finally:
            self._recovery = None
            self._stop_idle_reader()

    async def _replay_and_resync(self) -> None:
        while self._connected:
            gap = self._gap_count
            await asyncio.sleep(self._settled_at - asyncio.get_running_loop().time())
            if self._gap_count == gap:
                await self._outbox.replay()
            await self._disconnect_hooks_done()
            # When the subscription was lost again, its next recovery covers this gap too.
            if self._gap_count == gap and self._resync_due:
                self._resync_due = False
                self._longest_wait = 0.0
                await self._run_hooks(self._reconnect_hooks)
            if self._gap_count == gap:
                return

    async def _receive(self, message: str) -> None:
        """Handle one message. A reader that is stopped meanwhile ends after it."""
        reader = asyncio.current_task()
        self._receiving[reader] = None
        try:
            await self._handle(message)
        finally:
            limit = self._receiving.pop(reader)
        if limit is not None:
            limit.cancel()
            raise asyncio.CancelledError

    async def _handle(self, message: str) -> None:
        try:
            note = BroadcastNotification.model_validate_json(message)
        except ValidationError:
            get_logger("EventBroadcaster").warning(
                f"Discarding an invalid broadcast notification on channel {self._channel!r}"
            )
            return
        if note.notifier_id == self._id:
            return
        try:
            await run_callback(self.receive_broadcast, note)
        except Exception as exc:  # noqa: BLE001 - the reader outlives a failing override.
            get_logger("EventBroadcaster").error(
                f"Receiving a broadcast on {str(note.topics)[:MAX_NAME_LOGGED]} failed "
                f"{describe_error(exc, self.receive_broadcast)}"
            )

    @asynccontextmanager
    async def _connection(self) -> "AsyncGenerator[Broadcast]":
        """Open a connection to the backbone, and release it whatever state it is in."""
        channel = self._broadcast_type(self._broadcast_url)
        try:
            async with asyncio.timeout(self._operation_timeout):
                await channel.connect()
            yield channel
        finally:
            try:
                async with asyncio.timeout(self._operation_timeout):
                    await channel.disconnect()
            except Exception as exc:  # noqa: BLE001 - a dead connection may fail to close.
                get_logger("EventBroadcaster").debug(
                    f"Closing a broadcast connection failed ({type(exc).__name__})"
                )

    def _longest_backoff(self, failures: int) -> float:
        # The cap on the exponent keeps the float finite after days of failures.
        return min(self._backoff_min * 2.0 ** min(max(failures - 1, 0), 32), self._backoff_max)

    def _backoff(self, failures: int) -> float:
        wait = self._longest_backoff(failures)
        return random.uniform(wait / 2, wait)  # noqa: S311 - jitter, not a secret.
