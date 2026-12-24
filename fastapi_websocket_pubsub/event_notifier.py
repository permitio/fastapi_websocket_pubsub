import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextvars import Context, copy_context
from dataclasses import dataclass
from typing import Annotated

from fastapi_websocket_rpc import RpcChannel, RpcRefusedError
from fastapi_websocket_rpc.utils import gen_uid
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_pubsub.logger import describe_error, get_logger

ALL_TOPICS = "__EventNotifier_ALL_TOPICS__"
# A peer chooses the length of its topics and of its ID.
MAX_NAME_LOGGED = 200
SubscriberId = str
SubscriptionId = str
Topic = str
TopicList = list[Topic]
# Called with a Subscription and the event data. The data type is up to the application.
EventCallback = Callable[..., Awaitable[object]]
SubscriptionCallback = Callable[[SubscriberId, TopicList], Awaitable[object]]
ChannelRestriction = Callable[[TopicList, RpcChannel], Awaitable[object]]


@dataclass(frozen=True, slots=True, kw_only=True)
class TopicLimits:
    """How many topics a client may use, and how long they may be. None is no limit.

    A call past a limit is refused, which closes the connection with status 1008. Code of this
    server is not limited.

    Attributes:
        max_topics: Topics that one connection may hold, and that one call may name.
        max_length: Characters of one topic.
    """

    max_topics: int | None = 50_000
    max_length: int | None = 4096

    def __post_init__(self) -> None:
        for name in ("max_topics", "max_length"):
            limit = getattr(self, name)
            if limit is not None and limit <= 0:
                msg = f"{name} must be positive, or None for no limit"
                raise ValueError(msg)


class Subscription(BaseModel):
    """One subscriber's callback for a topic, identified independently of the subscriber.

    `channel` is the connection of the peer that subscribed, or None for a callback of this
    server. `context` holds the context variables of the call that subscribed. Neither is ever part
    of a dump, so they never reach a peer.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: SubscriptionId
    subscriber_id: SubscriberId
    topic: Topic
    callback: EventCallback | None = None
    notifier_id: str | None = None
    channel: Annotated[RpcChannel | None, SkipValidation] = Field(
        default=None, exclude=True, repr=False
    )
    context: Annotated[Context, SkipValidation] = Field(
        default_factory=copy_context, exclude=True, repr=False
    )


Subscribers = dict[SubscriberId, list[Subscription]]
# One set for all subscriptions, because pydantic's own takes half of the memory of each.
_FIELDS_SET = {"id", "subscriber_id", "topic", "callback", "channel"}


class EventNotifier:
    """Maintain local topic subscriptions and dispatch events on the current event loop.

    Args:
        topic_limits: What a client may subscribe to and name. The defaults of TopicLimits when
            None.
    """

    def __init__(self, *, topic_limits: TopicLimits | None = None) -> None:
        self.topic_limits = topic_limits or TopicLimits()
        self._topics: dict[Topic, Subscribers] = {}
        self._topics_held: dict[SubscriberId, dict[Topic, None]] = {}
        # By connection, not by subscriber ID.
        self._held_by_channel: Counter[RpcChannel] = Counter()
        self._on_subscribe_events: list[SubscriptionCallback] = []
        self._on_unsubscribe_events: list[SubscriptionCallback] = []
        self._channel_restrictions: list[ChannelRestriction] = []

    def gen_subscriber_id(self) -> SubscriberId:
        """Generate a subscriber ID."""
        return gen_uid()

    def gen_subscription_id(self) -> SubscriptionId:
        """Generate an ID for one topic subscription."""
        return gen_uid()

    def add_channel_restriction(self, restriction_callback: ChannelRestriction) -> None:
        """Register a check that can deny a subscription or publication by raising.

        It may also take topics out of the list it gets, and the call goes on without them.
        The reason of an RpcRefusedError reaches the peer. Any other exception denies the call
        with a generic reason.
        """
        self._channel_restrictions.append(restriction_callback)

    async def restrict(self, topics: TopicList | Topic, channel: RpcChannel) -> None:
        """Run every channel restriction on the topics, as subscribe and notify do.

        Args:
            topics: The topics the peer names in its call. A restriction that takes some out of
                this list lets the call go on without them.
            channel: The connection of that peer.

        Raises:
            RpcRefusedError: A restriction denied the call.
        """
        names = [topics] if isinstance(topics, str) else topics
        for restriction in self._channel_restrictions:
            try:
                await run_callback(restriction, names, channel)
            except RpcRefusedError:
                raise
            except Exception as exc:  # noqa: BLE001 - permission checks may raise.
                get_logger("EventNotifier").warning(
                    f"Channel restriction denied a call {describe_error(exc, restriction)}"
                )
                reason = "the server refused these topics"
                raise RpcRefusedError(reason) from None

    def topics_of(self, subscriber_id: SubscriberId) -> frozenset[Topic]:
        """Get the topics the subscriber holds now, empty for an unknown subscriber."""
        return frozenset(self._topics_held.get(subscriber_id, ()))

    async def subscribe(
        self,
        subscriber_id: SubscriberId,
        topics: TopicList | Topic,
        callback: EventCallback,
        channel: RpcChannel | None = None,
    ) -> list[Subscription]:
        """Register one callback per topic after all channel restrictions pass.

        Each topic counts once: a topic the subscriber holds already with the same callback,
        or for the same channel, keeps its subscription and gets no other. A subscriber may
        hold a topic with several callbacks of this server.

        Args:
            subscriber_id: Identity to use for unsubscribe and self-delivery checks.
            topics: A topic, a list of topics, or ALL_TOPICS for every current and future topic.
            callback: Async function called with the subscription and event data.
            channel: RPC channel to check when the request came from a client.

        Returns:
            The subscription of each topic, in the order given, held before or new. Empty when
            the channel closed during the checks.

        Raises:
            RpcRefusedError: A restriction denied the call, or the channel would hold more
                topics than `topic_limits` allows.
        """
        names = [topics] if isinstance(topics, str) else list(topics)
        if channel is not None:
            await self.restrict(names, channel)
            if channel.isClosed():
                # Its disconnect handlers ran already, so nothing would remove the topics again.
                return []
            self._limit_held(subscriber_id, names, channel)

        # Mutate the map without yielding. Hooks may subscribe or unsubscribe in turn.
        subscriptions = [
            self._hold(subscriber_id, topic, callback, channel) for topic in dict.fromkeys(names)
        ]
        await self.trigger_events(self._on_subscribe_events, subscriber_id, names)
        return subscriptions

    def _limit_held(
        self, subscriber_id: SubscriberId, topics: TopicList, channel: RpcChannel
    ) -> None:
        """Refuse topics that would take the channel past its limit."""
        limit = self.topic_limits.max_topics
        held = self._held_by_channel[channel]
        if limit is None or held + len(topics) <= limit:
            return
        added = sum(
            all(
                subscription.channel is not channel
                for subscription in self._topics.get(topic, {}).get(subscriber_id, ())
            )
            for topic in set(topics)
        )
        if held + added > limit:
            msg = f"a client may subscribe to at most {limit} topics"
            raise RpcRefusedError(msg)

    def _hold(
        self,
        subscriber_id: SubscriberId,
        topic: Topic,
        callback: EventCallback,
        channel: RpcChannel | None,
    ) -> Subscription:
        """Get the subscriber's matching subscription to the topic, adding it when missing."""
        subscriptions = self._topics.setdefault(topic, {}).setdefault(subscriber_id, [])
        for held in subscriptions:
            # Every subscribe call of a peer brings a new callback for the same connection.
            if held.channel is channel and (channel is not None or held.callback == callback):
                return held
        subscription = Subscription(
            id=self.gen_subscription_id(),
            subscriber_id=subscriber_id,
            topic=topic,
            callback=callback,
            channel=channel,
        )
        object.__setattr__(subscription, "__pydantic_fields_set__", _FIELDS_SET)
        subscriptions.append(subscription)
        if channel is not None:
            self._held_by_channel[channel] += 1
        self._topics_held.setdefault(subscriber_id, {})[topic] = None
        return subscription

    async def unsubscribe(
        self,
        subscriber_id: SubscriberId,
        topics: TopicList | Topic | None = None,
        channel: RpcChannel | None = None,
    ) -> None:
        """Remove matching subscriptions, or all for this subscriber if topics is None.

        Topics that the subscriber does not hold are skipped.

        Args:
            subscriber_id: The subscriber that holds the topics.
            topics: A topic, a list of topics, or None for all topics of the subscriber.
            channel: Remove only what this connection subscribed, when the request came from a
                client.
        """
        held = self._topics_held.get(subscriber_id, {})
        if topics is None:
            names = list(held)
        else:
            names = [topics] if isinstance(topics, str) else list(topics)
        known = [topic for topic in dict.fromkeys(names) if topic in held]
        self._release(subscriber_id, known, channel)
        skipped = len(set(names)) - len(known)
        if skipped:
            get_logger("EventNotifier").debug(
                f"Subscriber {subscriber_id[:MAX_NAME_LOGGED]!r} does not hold {skipped} "
                "of the topics"
            )
        await self.trigger_events(self._on_unsubscribe_events, subscriber_id, names)

    async def forget(self, subscriber_id: SubscriberId, channel: RpcChannel | None = None) -> None:
        """Remove a subscriber that left, with everything kept for it.

        Unsubscribe hooks run even when the subscriber held no topic.

        Args:
            subscriber_id: The subscriber that left.
            channel: Remove only what this connection subscribed. A peer that connected again
                under the same ID before its old connection ended keeps its new subscriptions.
        """
        released = self._release(
            subscriber_id, list(self._topics_held.get(subscriber_id, ())), channel
        )
        await self.trigger_events(self._on_unsubscribe_events, subscriber_id, released)

    def _release(
        self, subscriber_id: SubscriberId, topics: TopicList, channel: RpcChannel | None = None
    ) -> TopicList:
        """Remove held topics, of one channel if given, and return those no longer held."""
        held = self._topics_held.get(subscriber_id, {})
        released = []
        for topic in topics:
            subscribers = self._topics[topic]
            others = []
            for subscription in subscribers[subscriber_id]:
                if channel is not None and subscription.channel is not channel:
                    others.append(subscription)
                elif subscription.channel is not None:
                    self._count_released(subscription.channel)
            if others:
                subscribers[subscriber_id] = others
                continue
            del subscribers[subscriber_id]
            if not subscribers:
                del self._topics[topic]
            del held[topic]
            released.append(topic)
        if not held:
            self._topics_held.pop(subscriber_id, None)
        return released

    def _count_released(self, channel: RpcChannel) -> None:
        self._held_by_channel[channel] -= 1
        if not self._held_by_channel[channel]:
            del self._held_by_channel[channel]

    @staticmethod
    async def trigger_events(
        event_callbacks: list[SubscriptionCallback], subscriber_id: SubscriberId, topics: TopicList
    ) -> None:
        """Run lifecycle hooks concurrently after the subscription map changes."""
        await asyncio.gather(
            *(run_callback(callback, subscriber_id, topics) for callback in event_callbacks)
        )

    async def deliver(self, subscription: Subscription, data: object) -> None:
        """Send one event to one subscriber. Override it to observe or change every delivery.

        Args:
            subscription: The receiving subscription. A wildcard subscription names the topic
                of this event.
            data: The event data.

        Raises:
            Exception: Whatever the callback raises. The notifier handles it.
        """
        if subscription.callback is not None:
            await subscription.callback(subscription, data)

    async def trigger_callback(
        self,
        data: object,
        topic: Topic,
        subscriber_id: SubscriberId,
        subscription: Subscription,
    ) -> None:
        """Deliver an event and log the error of a callback, so that it stops no other delivery.

        WebSocketRpcEventNotifier uses this for callbacks of this server only. Override deliver
        to see every delivery.
        """
        try:
            await run_callback(self.deliver, subscription, data)
        except Exception as exc:  # noqa: BLE001 - arbitrary callback errors must be isolated.
            get_logger("EventNotifier").error(
                f"Subscriber {subscriber_id[:MAX_NAME_LOGGED]!r} callback for "
                f"{topic[:MAX_NAME_LOGGED]!r} failed "
                f"{describe_error(exc, subscription.callback)}"
            )

    async def notify(
        self,
        topics: TopicList | Topic,
        data: object = None,
        notifier_id: SubscriberId | None = None,
        channel: RpcChannel | None = None,
    ) -> None:
        """Check channel permissions, then deliver each topic to direct and wildcard listeners.

        Args:
            topics: The topics to publish on.
            data: The event data.
            notifier_id: The sender. Its own subscriptions do not get the event.
            channel: The connection of the peer that publishes, for the channel restrictions.
                Nothing is published when it closed during the checks.
        """
        names = [topics] if isinstance(topics, str) else list(topics)
        if channel is not None:
            await self.restrict(names, channel)
            if channel.isClosed():
                # With its last client a bridge leaves too, so other servers would miss the event.
                return
        # A snapshot: callbacks may subscribe or unsubscribe.
        receivers = [
            subscription for topic in names for subscription in self._receivers(topic, notifier_id)
        ]
        await self._dispatch(receivers, data)

    def _receivers(self, topic: Topic, notifier_id: SubscriberId | None) -> list[Subscription]:
        """List the subscriptions to a topic, then those to all topics under its name."""
        named = self._held_by_others(topic, notifier_id)
        if topic == ALL_TOPICS:
            return named
        # On one message, a peer runs its callbacks for the topic and those for all topics.
        reached = {subscription.channel for subscription in named} - {None}
        return named + [
            subscription.model_copy(update={"topic": topic})
            for subscription in self._held_by_others(ALL_TOPICS, notifier_id)
            if subscription.channel not in reached
        ]

    def _held_by_others(self, key: Topic, notifier_id: SubscriberId | None) -> list[Subscription]:
        return [
            subscription
            for subscriber_id, subscriptions in self._topics.get(key, {}).items()
            if subscriber_id != notifier_id
            for subscription in subscriptions
        ]

    async def _dispatch(self, receivers: Iterable[Subscription], data: object) -> None:
        """Deliver one event to all receivers at the same time."""
        await asyncio.gather(
            *(
                self.trigger_callback(
                    data, subscription.topic, subscription.subscriber_id, subscription
                )
                for subscription in receivers
            )
        )

    def register_subscribe_event(self, callback: SubscriptionCallback) -> None:
        """Call the hook with subscriber ID and topics after a subscription."""
        self._on_subscribe_events.append(callback)

    def register_unsubscribe_event(self, callback: SubscriptionCallback) -> None:
        """Call the hook with subscriber ID and topics after an unsubscribe."""
        self._on_unsubscribe_events.append(callback)
