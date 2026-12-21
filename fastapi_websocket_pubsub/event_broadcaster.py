import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Self, cast

from broadcaster import Broadcast, Event
from fastapi_websocket_rpc.utils import gen_uid
from pydantic import BaseModel, ValidationError

from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, TopicList
from fastapi_websocket_pubsub.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterable

    from fastapi_websocket_pubsub.event_notifier import EventNotifier, Subscription

logger = get_logger("EventBroadcaster")
NotifierId = str


class BroadcastNotification(BaseModel):
    """Wire format sent over the shared broadcast channel."""

    notifier_id: NotifierId
    topics: TopicList
    data: object = None


class EventBroadcasterException(Exception):  # noqa: N818 - public API name
    """The broadcaster could not complete a lifecycle operation."""


class BroadcasterAlreadyStarted(EventBroadcasterException):
    """A second reader was requested while one was already active."""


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

    Args:
        broadcast_url: Backend URL, including the driver scheme.
        notifier: Local notifier shared by this endpoint's subscribers.
        channel: Broker channel carrying all application topics.
        broadcast_type: Alternative broadcast transport implementation.
        is_publish_only: Skip the reader when using the default context.
    """

    def __init__(
        self,
        broadcast_url: str,
        notifier: "EventNotifier",
        channel: str = "EventNotifier",
        broadcast_type: type[Broadcast] | None = None,
        *,
        is_publish_only: bool = False,
    ) -> None:
        self.notifier = notifier
        self._broadcast_url = broadcast_url
        self._broadcast_type = broadcast_type or Broadcast
        self._channel = channel
        self._id = str(gen_uid())
        self._is_publish_only = is_publish_only
        self._listen_count = 0
        self._share_count = 0
        self._lock = asyncio.Lock()
        self._subscription_task: asyncio.Task[None] | None = None
        self.listening_broadcast_channel: Broadcast | None = None

    async def _broadcast(self, subscription: "Subscription", data: object) -> None:
        note = BroadcastNotification(notifier_id=self._id, topics=[subscription.topic], data=data)
        async with self._broadcast_type(self._broadcast_url) as publisher:
            await publisher.publish(self._channel, note.model_dump_json())

    async def connect(self, *, listen: bool = True, share: bool = True) -> None:
        """Acquire a reader and/or outbound subscription, shared across nested callers."""
        async with self._lock:
            if listen:
                await self.start_reader_task()
            try:
                if share and not self._share_count:
                    await self.notifier.subscribe(self._id, ALL_TOPICS, self._broadcast)
            except BaseException:
                if listen and not self._listen_count:
                    await self._stop_reader()
                raise
            self._listen_count += int(listen)
            self._share_count += int(share)

    async def close(self, *, listen: bool = True, share: bool = True) -> None:
        """Release a matching acquisition, stopping resources when the last caller leaves."""
        async with self._lock:
            try:
                if share and self._share_count:
                    self._share_count -= 1
                    if not self._share_count:
                        await self.notifier.unsubscribe(self._id)
            finally:
                if listen and self._listen_count:
                    self._listen_count -= 1
                    if not self._listen_count:
                        await self._stop_reader()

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
        """Connect once and return after the backend has registered our subscription."""
        if self._subscription_task is not None and not self._subscription_task.done():
            return self._subscription_task
        channel = self._broadcast_type(self._broadcast_url)
        try:
            await channel.connect()
        except Exception as exc:
            # Never include the URL, user info or raw driver exception in logs.
            logger.warning("Broadcast connection failed (%s)", type(exc).__name__)
            raise
        self.listening_broadcast_channel = channel
        ready = asyncio.Event()
        task = asyncio.create_task(self._read(channel, ready))
        self._subscription_task = task
        try:
            await ready.wait()
            if task.done():
                await task
        except BaseException:
            await self._stop_reader()
            raise
        return task

    async def _stop_reader(self) -> None:
        task, self._subscription_task = self._subscription_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def get_reader_task(self) -> asyncio.Task[None] | None:
        """Get the shared reader task, if one was started."""
        return self._subscription_task

    async def wait_until_done(self) -> None:
        """Wait for the current reader without cancelling it when the caller is cancelled."""
        if self._subscription_task is not None:
            await asyncio.shield(self._subscription_task)

    async def _read(self, channel: Broadcast, ready: asyncio.Event) -> None:
        try:
            async with channel.subscribe(channel=self._channel) as subscriber:
                ready.set()
                # permit-broadcaster 0.2.7 declares an optional iterator but yields events.
                async for event in cast("AsyncIterable[Event]", subscriber):
                    try:
                        note = BroadcastNotification.model_validate_json(event.message)
                    except ValidationError:
                        logger.warning("Discarding an invalid broadcast notification")
                        continue
                    if note.notifier_id != self._id:
                        await self.notifier.notify(note.topics, note.data, notifier_id=self._id)
        except Exception as exc:
            logger.warning("Broadcast reader stopped (%s)", type(exc).__name__)
            raise
        finally:
            self.listening_broadcast_channel = None
            ready.set()
            await channel.disconnect()
