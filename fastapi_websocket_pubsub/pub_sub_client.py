import asyncio
import math
import os
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, Self, cast
from urllib.parse import urlsplit

from fastapi_websocket_rpc import RpcChannel, WebSocketRpcClient
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from websockets.exceptions import InvalidURI

from fastapi_websocket_pubsub.callbacks import run_callback
from fastapi_websocket_pubsub.event_notifier import ALL_TOPICS, MAX_NAME_LOGGED
from fastapi_websocket_pubsub.exceptions import (
    PubSubClientException,
    PubSubClientInvalidStateException,
)
from fastapi_websocket_pubsub.logger import describe_error, get_logger
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventClientMethods

if TYPE_CHECKING:
    from collections.abc import Coroutine, Generator

    from fastapi_websocket_rpc import RpcMethodsBase
    from fastapi_websocket_rpc.schemas import RpcResponse

    from fastapi_websocket_pubsub.event_notifier import Topic, TopicList

# Called with the client and the channel.
PubSubOnConnectCallback = Callable[..., Awaitable[object]]
# Called with the channel.
DisconnectCallback = Callable[..., Awaitable[object]]
# Called with the keyword arguments topic and data.
TopicCallback = Callable[..., Awaitable[object]]

# A connection that ended sooner is a short one. The waits after those only have to slow down a
# server that accepts each connection and then dies, which ends them sooner than this.
SETTLED_SECONDS = 5
MIN_WAIT_SECONDS = 0.1
MAX_WAIT_SECONDS = 10
# After a refusal. A repaired token or key lets the client in again within this time.
MAX_REFUSAL_WAIT_SECONDS = 5
# For the answer to subscribe. A server that starts again and gets all its clients back at once may
# answer the last ones late. To drop them then would only add to its load.
SUBSCRIBE_TIMEOUT_SECONDS = 120
# Environment variables that replace the three limits above.
MAX_WAIT_VARIABLE = "WS_PUBSUB_MAX_WAIT_SECONDS"
MAX_REFUSAL_WAIT_VARIABLE = "WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS"
SUBSCRIBE_TIMEOUT_VARIABLE = "WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS"
# The first wait goes up to 1 second, whatever the limit is.
LOWEST_LIMIT_SECONDS = 1
# A higher one, such as a value meant as milliseconds, would keep a client away for hours.
HIGHEST_LIMIT_SECONDS = 3600
UNSUBSCRIBE_TIMEOUT = 30
# For the ping that tells whether the connection was lost when a connect callback failed.
LOSS_CHECK_TIMEOUT = 1
POLICY_VIOLATION = 1008
INTERNAL_ERROR = 1011
TRY_AGAIN_LATER = 1013
REFUSED_HANDSHAKES = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})
ALREADY_RUNNING = "Client already running"

# The callbacks that the current task runs in, or was started by.
_enclosing_callbacks: ContextVar[frozenset[object]] = ContextVar(
    "_enclosing_callbacks", default=frozenset()
)


class SubscriptionsRefusedError(PubSubClientException):
    """The server refused topics, while the client connects or in a later call of subscribe.

    A server since 2.0 closes the connection with status 1008, and the error contains its reason.
    An earlier one replies False, which raises this error only while the client connects. The
    error ends a client that connects and does not try again.
    """


class _Completed:
    """A local subscription is complete even before an event loop exists."""

    def __await__(self) -> "Generator[None, None, None]":
        yield from ()


def _limit_from_environment(variable: str, default: float) -> float:
    """Return the seconds that an environment variable sets, or else the default.

    An empty variable counts as unset. A mistake is logged, and must neither stop the client nor
    take away its waits.
    """
    text = os.environ.get(variable, "").strip()
    if not text:
        return default
    try:
        seconds = float(text)
    except ValueError:
        seconds = math.nan  # It is in no range.
    if LOWEST_LIMIT_SECONDS <= seconds <= HIGHEST_LIMIT_SECONDS:
        return seconds
    get_logger("PubSubClient").warning(
        f"{variable} must be a number of seconds from {LOWEST_LIMIT_SECONDS} to "
        f"{HIGHEST_LIMIT_SECONDS}. Using the default of {default:g}"
    )
    return default


class _Backoff:
    """Decide how long the client waits before it connects again.

    Args:
        max_wait: Longest wait in seconds after a failure that is no refusal.
        max_refusal_wait: Longest wait after a refusal.
    """

    def __init__(
        self,
        max_wait: float = MAX_WAIT_SECONDS,
        max_refusal_wait: float = MAX_REFUSAL_WAIT_SECONDS,
    ) -> None:
        self._max_wait = max_wait
        self._max_refusal_wait = max_refusal_wait
        # Attempts that the server did not answer, and connections that it accepted and soon
        # refused, or that an error of the client ended. Each count sets the waits after its own
        # kind. After a refusal both do.
        self._unanswered = 0
        self._failed = 0
        # Whether the last connection that the server served was a short one.
        self._was_short = False

    def next_wait(
        self,
        lasted: float,
        close_code: int | None,
        *,
        answered: bool,
        closed: bool,
        handshake_refused: bool,
        took: float,
    ) -> float:
        """Return the seconds to wait after a connection, or an attempt, that ended.

        There is no wait after a connection that the server served and that a close or a loss
        ended. Only if it and the one before it were short, the client waits up to 1 second.
        Without that, a server that accepts each connection and then dies would get a tight
        loop. A close code that refuses the client counts as such only on a short connection.
        On a longer one, such as when a token expires, it is an ordinary close.

        Args:
            lasted: Seconds that the connection worked, 0 if it never did.
            close_code: Code the connection closed with, if any.
            answered: Whether the server accepted the topics of the client.
            closed: Whether a close or a loss ended it, and not another error.
            handshake_refused: Whether the server refused the client before a connection opened.
            took: Seconds from the start of the attempt to its end.
        """
        refused = handshake_refused or close_code in {POLICY_VIOLATION, TRY_AGAIN_LATER}
        short = lasted < SETTLED_SECONDS
        if answered and closed and not (refused and short):
            self._unanswered = self._failed = 0
            again = short and self._was_short
            self._was_short = short
            return self._random_wait(1) if again else 0
        if answered and not short:
            # Another error ended it, such as a message that the client cannot read.
            self._unanswered = self._failed = 0
        elif answered and not refused:
            self._unanswered = 0
        if refused:
            longest = min(2 ** (self._unanswered + self._failed), self._max_refusal_wait)
        else:
            failures = self._failed if answered else self._unanswered
            longest = min(2**failures, self._max_wait)
        if answered:
            self._failed += 1
        else:
            self._unanswered += 1
        wait: float = self._random_wait(longest)
        if handshake_refused:
            # A server may hold its refusal back to slow clients down. The two waits must not add up
            # for a client whose token works again. But clients that were refused together must not
            # come back together, so the same draw, scaled to the first wait of 1 second, stays.
            wait = max(wait / longest, wait - took)
        return wait

    @staticmethod
    def _random_wait(longest: float) -> float:
        return random.uniform(MIN_WAIT_SECONDS, longest)  # noqa: S311 - jitter, not cryptography.


class _Retry:
    """Decide whether the RPC client tries again after a failed attempt.

    By default it does not, and the PubSub client does, so that one backoff lasts across
    connections. The RPC client does not ask after an error in the configuration.
    """

    def __init__(self, config: Mapping[str, object] | Literal[False] | None) -> None:
        self._config = config
        self.asked = False

    # A RetryCallState of Tenacity, which only the RPC client depends on.
    def __call__(self, attempt: Any) -> bool | Awaitable[bool]:  # noqa: ANN401
        self.asked = True
        if self._config is None or self._config is False:
            return False
        decide = cast("Callable[[Any], bool | Awaitable[bool]] | None", self._config.get("retry"))
        if decide is None:
            return bool(attempt.outcome.failed)
        return decide(attempt)


def _server_name(uri: str) -> str:
    """Name the server in logs without the credentials, path and query of its URL."""
    parts = urlsplit(uri)
    # The "@" belongs before the host, so this URL names no server for certain.
    if "@" in parts.path + parts.query + parts.fragment:
        return "the server"
    return parts.netloc.rpartition("@")[2] or "the server"


class PubSubClient:
    """Subscribe and publish over a reconnecting WebSocket RPC channel.

    When a connection that worked ends, the client connects again at once, or within a second if
    the one before it was short too. After failed attempts and refusals it waits longer each time.
    The environment variables WS_PUBSUB_MAX_WAIT_SECONDS and WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS
    set the longest of these waits. The defaults are 10 seconds, and 5 seconds after a refusal.
    WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS sets how long the server may take to answer subscribe, 120
    seconds by default. The client reads them when it starts. Each takes a number from 1 to 3600.
    After status 401 or 403 the wait counts from the start of the refused attempt, but a random one
    of up to 1 second always stays.

    Args:
        topics: Initial topics to subscribe to on every connection.
        callback: Async handler called with topic and data keyword arguments.
        methods_class: RpcEventClientMethods, a subclass of it, or a factory. It gets this client.
        retry_config: Tenacity options for the attempts to connect, whose last error ends the
            client. False makes one attempt. Either way the client connects again after an open
            connection was closed or lost, with the waits above. By default they hold for the
            attempts too, and every failure is retried. An error in the configuration, such as an
            invalid URI, always ends the client.
        keep_alive: RPC ping interval in seconds, or zero to disable.
        on_connect: Hooks called with the client and channel after subscription.
        on_disconnect: Hooks called with the channel on disconnection.
        server_uri: Connect to this URI on entering the async context.
        **kwargs: Additional connection options passed to WebSocketRpcClient.
    """

    def __init__(
        self,
        topics: "TopicList | None" = None,
        callback: TopicCallback | None = None,
        methods_class: "Callable[[PubSubClient], RpcMethodsBase] | None" = None,
        retry_config: Mapping[str, object] | Literal[False] | None = None,
        keep_alive: float = 0,
        *,
        on_connect: Sequence[PubSubOnConnectCallback] | None = None,
        on_disconnect: Sequence[DisconnectCallback] | None = None,
        server_uri: str | None = None,
        **kwargs: Any,
    ) -> None:
        self._server_uri = server_uri
        self._methods = (methods_class or RpcEventClientMethods)(self)
        self._callbacks: dict[str, list[TopicCallback]] = {}
        self._connect_kwargs = kwargs
        self._retry_config = (
            dict(retry_config) if isinstance(retry_config, Mapping) else retry_config
        )
        self._keep_alive = keep_alive
        self._on_connect = on_connect or []
        self._on_disconnect = on_disconnect or []
        self._run_task: asyncio.Task[None] | None = None
        self._run_ended: asyncio.Future[None] | None = None
        self._disconnect_signal = asyncio.Event()
        # Set while the client is ready. The end of a run sets it and puts a new one in its place.
        self._ready_event = asyncio.Event()
        self._failure: Exception | None = None
        self._rpc_channel: RpcChannel | None = None
        self._running_callbacks: set[object] = set()
        self._opened = False
        self._answered_at: float | None = None
        # Whether a connect callback failed, and not because the connection was lost.
        self._callback_failed = False
        self._subscribe_timeout: float = SUBSCRIBE_TIMEOUT_SECONDS
        # The connection whose server has not accepted the topics yet.
        self._subscribing: RpcChannel | None = None
        if topics is not None and topics:
            if callback is None:
                msg = "Specify a callback for the initial subscription topics"
                raise ValueError(msg)
            for topic in topics:
                self.subscribe(topic, callback)

    def is_ready(self) -> bool:
        """Return whether this connection has completed its subscriptions."""
        return self._ready_event.is_set()

    async def wait_until_done(self) -> None:
        """Wait until the client ends, and raise the error that ended it, if any.

        It waits for a client that start_client started. Cancelling the wait cancels the client.
        """
        if self._run_task is not None:
            await self._run_task

    def wait_until_ready(self, *, create_event: bool = True) -> "Coroutine[Any, Any, bool]":
        """Wait until the client is connected and the server accepted its topics.

        A client that is not running yet, or was stopped before, is awaited until it starts.

        Raises:
            PubSubClientInvalidStateException: The client is not started and create_event is
                False. Its connection failed: the cause is the error that ended it. Or it was
                disconnected or cancelled during the wait.
        """
        if not create_event and self._run_task is None and not self.is_ready():
            msg = "Start the client before waiting for readiness"
            raise PubSubClientInvalidStateException(msg)
        return self._wait_until_ready(self._ready_event)

    async def _wait_until_ready(self, ready: asyncio.Event) -> bool:
        # The connection can be lost again before this task runs.
        while not self.is_ready():
            if self._failure is None:
                await ready.wait()
            if self._failure is not None:
                msg = "The client stopped because its connection failed"
                raise PubSubClientInvalidStateException(msg) from self._failure
            if ready is not self._ready_event:
                msg = "The client was stopped"
                raise PubSubClientInvalidStateException(msg)
        return True

    async def __aenter__(self) -> Self:
        if self._server_uri is not None:
            self.start_client(self._server_uri)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    async def disconnect(self) -> None:
        """Stop the client in any phase, and wait until its connection is closed.

        It does not raise when the client was never started, was cancelled or has failed:
        wait_until_done raises the failure. A callback may call it too. The call then returns
        at once, because the client cancels its callbacks before it ends.
        """
        self._disconnect_signal.set()
        if not self._running_callbacks.isdisjoint(_enclosing_callbacks.get()):
            return
        task = self._run_task
        # A task that is done may belong to an event loop that is closed.
        ends = [end for end in (task, self._run_ended) if end is not None and not end.done()]
        if ends:
            # Cancelling this call must not cancel the client, which may be what cancels it.
            await asyncio.shield(asyncio.gather(*ends, return_exceptions=True))
        if task is not None and self._run_task is task:
            self._run_task = None
            if not task.cancelled():
                # Without this, asyncio logs the failure as one that nobody retrieved.
                task.exception()

    async def run(self, uri: str, *, wait_on_reader: bool = True) -> None:
        """Reconnect after a remote disconnect until stopped or cancelled.

        Cancelling it, or calling disconnect, ends it in any phase: while it connects, waits
        to connect again, runs the connect callbacks or reads. A disconnect before the run ends
        it at once.

        Args:
            uri: WebSocket URL of the PubSub endpoint.
            wait_on_reader: Connect again after a connection ends. When False, the client stays
                without a connection until it is stopped.

        Raises:
            PubSubClientInvalidStateException: The client is running.
            InvalidURI: The URI is not a WebSocket URL.
            TypeError: The client was created with an unknown connection option.
        """
        if self._run_ended is not None:
            raise PubSubClientInvalidStateException(ALREADY_RUNNING)
        self._failure = None
        ended = self._run_ended = asyncio.get_running_loop().create_future()
        try:
            if not self._disconnect_signal.is_set():
                await self._run_until_stopped(uri, wait_on_reader=wait_on_reader)
        except Exception as error:
            self._failure = error
            raise
        finally:
            self._ready_event.set()
            # An event belongs to the loop it was used in. The next run may be in another one.
            self._ready_event = asyncio.Event()
            self._disconnect_signal = asyncio.Event()
            self._run_ended = None
            ended.set_result(None)

    async def _run_until_stopped(self, uri: str, *, wait_on_reader: bool) -> None:
        connections = asyncio.create_task(self._reconnect(uri, wait_on_reader=wait_on_reader))
        stopped = asyncio.create_task(self._disconnect_signal.wait())
        try:
            await asyncio.wait({connections, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if connections.done():
                connections.result()
        finally:
            connections.cancel()
            stopped.cancel()
            await asyncio.gather(connections, stopped, return_exceptions=True)

    async def _reconnect(self, uri: str, *, wait_on_reader: bool) -> None:
        max_wait = _limit_from_environment(MAX_WAIT_VARIABLE, MAX_WAIT_SECONDS)
        max_refusal_wait = _limit_from_environment(
            MAX_REFUSAL_WAIT_VARIABLE, MAX_REFUSAL_WAIT_SECONDS
        )
        self._subscribe_timeout = _limit_from_environment(
            SUBSCRIBE_TIMEOUT_VARIABLE, SUBSCRIBE_TIMEOUT_SECONDS
        )
        own_timeout = self._connect_kwargs.get("default_response_timeout")
        if own_timeout is not None:
            self._subscribe_timeout = own_timeout
        get_logger("PubSubClient").info(
            f"The client waits {max_wait:g}s at most to connect again, {max_refusal_wait:g}s after "
            f"a refusal, and {self._subscribe_timeout:g}s for the answer to subscribe"
        )
        backoff = _Backoff(max_wait, max_refusal_wait)
        while True:
            retry = _Retry(self._retry_config)
            client = WebSocketRpcClient(
                uri,
                self._methods,
                retry_config={**(self._retry_config or {}), "retry": retry},
                keep_alive=self._keep_alive,
                on_connect=[self._primary_on_connect],
                on_disconnect=[
                    self._primary_on_disconnect,
                    *(partial(self._run_callback, callback) for callback in self._on_disconnect),
                ],
                **self._connect_kwargs,
            )
            self._opened = False
            self._subscribing = None
            self._answered_at = None
            connected = False
            error: Exception | None = None
            started = asyncio.get_running_loop().time()
            try:
                async with client:
                    connected = True
                    get_logger("PubSubClient").info(f"Connected to {_server_name(uri)}")
                    if wait_on_reader:
                        await client.wait_on_reader()
                    else:
                        await self._disconnect_signal.wait()
            except Exception as failure:
                if not connected and not retry.asked:
                    raise self._configuration_error(failure) from None
                gave_up = self._retry_config is not None and not connected
                if gave_up or self._retry_config is False:
                    self._raise_refusal(client, failure)
                    raise
                error = failure
            # A callback can fail with the same error, from a call over another connection.
            closed = error is None or (
                isinstance(error, RpcChannelClosedException) and not self._callback_failed
            )
            wait = backoff.next_wait(
                self._lasted(),
                self._close_code(client),
                answered=self._answered_at is not None,
                closed=closed,
                handshake_refused=self._handshake_refused(error),
                took=asyncio.get_running_loop().time() - started,
            )
            # The RPC client has logged the reason.
            get_logger("PubSubClient").info(
                f"Connecting to {_server_name(uri)} again in {wait:.1f}s"
            )
            await asyncio.sleep(wait)

    @staticmethod
    def _configuration_error(error: Exception) -> Exception:
        """Log an error that no other attempt solves, and return it."""
        if isinstance(error, InvalidURI):
            # A new error, which stands alone.
            error = InvalidURI("The URL of the server", error.msg)
        get_logger("PubSubClient").error(
            f"The configuration of the client is wrong ({type(error).__name__}): {error}"
        )
        return error

    def _raise_refusal(self, client: WebSocketRpcClient, failure: Exception) -> None:
        """Raise SubscriptionsRefusedError if the server closed to refuse the topics."""
        if self._subscribing is None or not isinstance(failure, RpcChannelClosedException):
            return
        if client.channel is self._subscribing:
            self._raise_if_refused(client.channel, failure)

    @staticmethod
    def _raise_if_refused(channel: RpcChannel, failure: RpcChannelClosedException) -> None:
        # A call can end before the channel has the status, but not before its socket has it.
        if channel.socket.close_code == POLICY_VIOLATION:
            reason = channel.socket.close_reason
            msg = f"The server refused the subscriptions of the client: {reason!r}"
            raise SubscriptionsRefusedError(msg) from failure

    def _lasted(self) -> float:
        """Return for how many seconds the last connection worked.

        It works once the server accepted the topics, and never did if a connect callback
        failed: one that takes long to fail must not end the growth of the waits.
        """
        if self._answered_at is None or self._callback_failed:
            return 0
        return asyncio.get_running_loop().time() - self._answered_at

    @staticmethod
    def _close_code(client: WebSocketRpcClient) -> int | None:
        try:
            return client.channel.close_code
        except RuntimeError:  # The handshake failed.
            return None

    def _handshake_refused(self, error: Exception | None) -> bool:
        """Return whether the server answered the handshake with status 401 or 403."""
        # Later errors can be those of a connect callback, which may have a status of their own.
        if self._opened:
            return False
        # The error of websockets has the response, and the one of websocket-client the status.
        status = getattr(getattr(error, "response", error), "status_code", None)
        return status in REFUSED_HANDSHAKES

    async def _primary_on_connect(self, channel: RpcChannel) -> None:
        self._opened = True
        self._callback_failed = False
        self._rpc_channel = channel
        await self._subscribe_all(channel)
        self._answered_at = asyncio.get_running_loop().time()
        self._ready_event.set()
        callbacks = [partial(self._run_callback, callback) for callback in self._on_connect]
        try:
            await channel.on_handler_event(callbacks, self, channel)
        except Exception:
            # A callback that uses the server in another way, such as over HTTP, can notice before
            # this connection does that the server is gone. The ping then raises
            # RpcChannelClosedException, because the loss and not the callback ended it.
            with suppress(TimeoutError):
                await channel.call("_ping_", timeout=LOSS_CHECK_TIMEOUT)
            self._callback_failed = True
            raise

    async def _subscribe_all(self, channel: RpcChannel) -> None:
        subscribed: set[str] = set()
        # The application can add and remove topics while the server answers.
        while subscribed != self._callbacks.keys():
            if added := [topic for topic in self._callbacks if topic not in subscribed]:
                self._subscribing = channel
                answer = await self._ask(channel, "subscribe", added)
                self._subscribing = None
                if answer.result is False:
                    msg = "The server refused the subscriptions of the client"
                    raise SubscriptionsRefusedError(msg)
                subscribed.update(added)
            else:
                removed = list(subscribed - self._callbacks.keys())
                await self._ask(channel, "unsubscribe", removed)
                subscribed.difference_update(removed)
        if channel.isClosed():
            msg = "The connection closed before the client was ready"
            raise RpcChannelClosedException(msg)

    async def _primary_on_disconnect(self, _channel: RpcChannel) -> None:
        self._ready_event.clear()
        self._rpc_channel = None

    async def _run_callback(
        self, callback: Callable[..., Awaitable[object]], *args: object, **kwargs: object
    ) -> None:
        """Await a callback, marked so that disconnect does not wait for its own caller."""
        marker = object()
        self._running_callbacks.add(marker)
        _enclosing_callbacks.set(_enclosing_callbacks.get() | {marker})
        try:
            await run_callback(callback, *args, **kwargs)
        finally:
            self._running_callbacks.discard(marker)

    def subscribe(
        self, topic: "Topic", callback: TopicCallback
    ) -> "Awaitable[RpcResponse[bool] | None]":
        """Register a callback for a topic, before or after the client connects.

        Await the result: a client that is ready asks the server for a new topic only then. The
        client keeps the topic and subscribes to it on every connection. A server that refuses
        it closes each of them, until the application unsubscribes the topic. After 120 seconds
        without an answer, or after default_response_timeout, the client closes the connection
        and connects again. WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS replaces the 120 seconds.

        Args:
            topic: A topic, or ALL_TOPICS for every topic.
            callback: Async function called with the keyword arguments topic and data. Adding it
                twice calls it twice.

        Returns:
            An awaitable for the reply of the server, or for None when there is nothing to ask.
            It raises SubscriptionsRefusedError when the server closes the connection to refuse
            the topic, and RpcChannelClosedException when it closes for another reason. In a topic
            or connect callback, that close cancels the callback instead.
        """
        first = topic not in self._callbacks
        self._callbacks.setdefault(topic, []).append(callback)
        if first and self.is_ready() and self._rpc_channel is not None:
            return self._subscribe_later(self._rpc_channel, topic)
        return _Completed()

    async def _subscribe_later(self, channel: RpcChannel, topic: "Topic") -> "RpcResponse[bool]":
        try:
            return await self._ask(channel, "subscribe", [topic])
        except RpcChannelClosedException as failure:
            self._raise_if_refused(channel, failure)
            raise

    def unsubscribe(self, topic: "Topic") -> "Awaitable[RpcResponse[bool] | None]":
        """Remove a topic with all its callbacks, or every topic for ALL_TOPICS.

        Await the result: a client that is ready tells the server only then. A server before
        1.0.1 cannot drop a topic and never answers. After 30 seconds without an answer, or
        after default_response_timeout, the client closes the connection, and connects again
        with the topics it still has.

        Returns:
            An awaitable for the reply of the server, or for None when there is nothing to tell.
            It raises RpcChannelClosedException when the connection closes before the reply. In
            a topic or connect callback, that close cancels the callback instead.
        """
        if topic == ALL_TOPICS:
            topics = list(self._callbacks)
            self._callbacks.clear()
        elif self._callbacks.pop(topic, None) is not None:
            topics = [topic]
        else:
            return _Completed()
        if topics and self.is_ready() and self._rpc_channel is not None:
            return self._ask(self._rpc_channel, "unsubscribe", topics)
        return _Completed()

    async def _ask(
        self,
        channel: RpcChannel,
        method: Literal["subscribe", "unsubscribe"],
        topics: "list[Topic]",
    ) -> "RpcResponse[bool]":
        """Call a method of the server, and close the connection if it does not answer in time."""
        limit = channel.default_response_timeout
        if limit is None:
            limit = self._subscribe_timeout if method == "subscribe" else UNSUBSCRIBE_TIMEOUT
        try:
            answer = await channel.call(method, {"topics": topics}, timeout=limit)
        except TimeoutError as failure:
            problem = f"The server did not answer {method}"
            # A server before 1.0.1 has no unsubscribe method. The call ends all its subscriptions
            # of this client, without a reply and without a close.
            hint = ", as releases before 1.0.1 do" if method == "unsubscribe" else ""
            get_logger("PubSubClient").warning(
                f"{problem} in {limit:g} seconds{hint}. Connecting again"
            )
            # After a normal close, the RPC client would log a warning of its own.
            await channel.close(INTERNAL_ERROR, f"no answer to {method}")
            msg = f"{problem}, so the client closed the connection"
            raise RpcChannelClosedException(msg) from failure
        return cast("RpcResponse[bool]", answer)

    async def publish(
        self,
        topics: "TopicList",
        data: object = None,
        *,
        sync: bool = True,
        notifier_id: str | None = None,
    ) -> "RpcResponse[bool]":
        """Publish an event to the other subscribers, and return the reply of the server.

        Args:
            topics: Topics to publish on.
            data: Event data that JSON can carry.
            sync: Have the server reply after it handed the event to its subscribers. When
                False, it replies before that.
            notifier_id: Sender that does not get the event, instead of this client. With any
                other ID, this client gets its own event if it subscribed to the topic.

        Raises:
            PubSubClientInvalidStateException: The client is not ready.
            RpcChannelClosedException: The connection closed before the reply, for example
                because the server refused the call.
        """
        if not self.is_ready() or self._rpc_channel is None:
            msg = "Client not connected"
            raise PubSubClientInvalidStateException(msg)
        args = {"topics": topics, "data": data, "sync": sync, "notifier_id": notifier_id}
        return cast("RpcResponse[bool]", await self._rpc_channel.call("publish", args))

    async def trigger_topic(self, topic: "Topic", data: object = None) -> None:
        """Notify matching local callbacks without modifying stored wildcard registrations."""
        callbacks = [
            callback
            for key in dict.fromkeys((topic, ALL_TOPICS))
            for callback in self._callbacks.get(key, [])
        ]
        results = await asyncio.gather(
            *(self._run_callback(callback, data=data, topic=topic) for callback in callbacks),
            return_exceptions=True,
        )
        for callback, result in zip(callbacks, results, strict=True):
            if isinstance(result, BaseException):
                get_logger("PubSubClient").error(
                    f"A callback for topic {topic[:MAX_NAME_LOGGED]!r} failed "
                    f"{describe_error(result, callback)}"
                )

    def start_client(
        self,
        server_uri: str,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        wait_on_reader: bool = True,
    ) -> None:
        """Start the client on the running loop, or run it to its end outside a loop.

        Args:
            server_uri: WebSocket URL of the PubSub endpoint.
            loop: Event loop to use instead of the running one.
            wait_on_reader: Connect again after a connection ends, as in run.

        Raises:
            PubSubClientInvalidStateException: The client is running.
        """
        scheduled = self._run_task is not None and not self._run_task.done()
        if scheduled or self._run_ended is not None:
            raise PubSubClientInvalidStateException(ALREADY_RUNNING)
        self._disconnect_signal = asyncio.Event()
        self._failure = None
        if loop is None:
            with suppress(RuntimeError):
                loop = asyncio.get_running_loop()
        runner = self.run(server_uri, wait_on_reader=wait_on_reader)
        if loop is None:
            asyncio.run(runner)
        elif loop.is_running():
            self._run_task = loop.create_task(runner)
            self._run_task.add_done_callback(self._log_failure)
        else:
            loop.run_until_complete(runner)

    @staticmethod
    def _log_failure(task: asyncio.Task[None]) -> None:
        # The application may not wait for the task.
        if not task.cancelled() and (error := task.exception()) is not None:
            get_logger("PubSubClient").error(
                f"The client stopped and does not connect again ({type(error).__name__})"
            )

    def start_client_async(
        self, server_uri: str, loop: asyncio.AbstractEventLoop | None = None
    ) -> None:
        """Start the client as start_client does, for one connection only."""
        self.start_client(server_uri, loop, wait_on_reader=False)
