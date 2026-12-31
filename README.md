# FastAPI WebSocket Pub/Sub

Send events from a FastAPI application to Python clients subscribed to a topic. A single
WebSocket carries many topics in both directions. One process needs no broker. Multiple
workers can share events through Redis, PostgreSQL or Kafka.

[CI results][ci] [![PyPI][pypi-badge]][pypi]

## See a live event

Use three terminals in the same directory. This example binds to loopback and needs no
credentials. It sends one order update, displays the topic and payload, then closes the client.

### 1. Start a server

Install the [published package][pypi] in an empty directory with [uv][uv].

```sh
uv venv --python 3.14
source .venv/bin/activate
uv pip install fastapi-websocket-pubsub uvicorn
```

Save this as `server.py`.

```python
from fastapi import FastAPI

from fastapi_websocket_pubsub import PubSubEndpoint

app = FastAPI()
endpoint = PubSubEndpoint()
endpoint.register_route(app, "/pubsub")


@app.post("/ship/{order_id}")
async def ship(order_id: int):
    await endpoint.publish(["orders.shipped"], data={"order_id": order_id})
    return {"order_id": order_id}
```

```sh
uvicorn server:app --host 127.0.0.1 --port 8000
```

### 2. Subscribe to the topic

Save this as `client.py`. The client waits for the connection and the subscription before
printing `Ready`. The callback receives the event as two keyword arguments, `topic` and `data`.

```python
import asyncio

from fastapi_websocket_pubsub import PubSubClient


async def main():
    received = asyncio.Event()

    async def on_shipped(*, topic, data):
        print(topic, data)
        received.set()

    async with PubSubClient(server_uri="ws://127.0.0.1:8000/pubsub") as client:
        await client.wait_until_ready()
        await client.subscribe("orders.shipped", on_shipped)
        print("Ready")
        await received.wait()


asyncio.run(main())
```

Run it in the second terminal.

```sh
source .venv/bin/activate
python client.py
```

### 3. Publish the event

When the client prints `Ready`, send a request in the third terminal.

```sh
curl --fail --request POST http://127.0.0.1:8000/ship/42
```

The second terminal should print `orders.shipped {'order_id': 42}`. Start the client again
to receive another event. Use Ctrl+C to stop the server.

## Use it in an application

- **Publish from a client.** After `await client.wait_until_ready()`, use
  `await client.publish(["orders.shipped"], data={"order_id": 42})` to reach other subscribers.
- **Change subscriptions.** Keep the client context open and call
  `await client.unsubscribe("orders.shipped")` when you no longer need that topic.
- **Handle events in the server.** `await endpoint.subscribe("orders.shipped", callback)` calls
  the async function `callback(subscription, data)` for each event. The topic is
  `subscription.topic`.
- **Receive every topic.** Subscribe a client or the endpoint to `ALL_TOPICS`, which you import from
  `fastapi_websocket_pubsub`.
- **Share events between processes.** Install the driver extra on every server and give each
  instance the same broker URL through `PubSubEndpoint(broadcaster=os.environ["BROADCAST_URL"])`.
  `endpoint.register_route(app)` and `await endpoint.main_loop(websocket)` both start the bridge.
  Keep credentials out of source files and logs.
- **Handle disconnects.** The client can reconnect and resubscribe. If a missed event matters,
  fetch the current state on reconnect. The library doesn't keep a replay log.
- **Protect the routes.** The example accepts local clients and publishers without authentication.
  Authenticate the WebSocket and HTTP routes, [authorize each publish and subscription][refuse],
  and use `wss://` for network connections. Choose topic names that don't expose personal data.
- **Send credentials from a client.** Send a token in a header, not in the URL, because servers and
  proxies commonly log request URLs. Uvicorn's access log does. `PubSubClient` passes options that
  it doesn't know to the WebSocket client: `additional_headers={"Authorization": f"Bearer {token}"}`
  for `websockets`, the default, or `header=` with the same value for the `websocket-client`
  transport of [the RPC library][rpc].

| Server backend | Install in the active environment |
| --- | --- |
| Redis | `uv pip install 'fastapi-websocket-pubsub[redis]'` |
| PostgreSQL | `uv pip install 'fastapi-websocket-pubsub[postgres]'` |
| Kafka | `uv pip install 'fastapi-websocket-pubsub[kafka]'` |
| All three | `uv pip install 'fastapi-websocket-pubsub[all]'` |

## Keep a client connected

`client.start_client(uri)`, or entering
the client's context, starts a task that connects, subscribes to the client's topics and connects
again whenever the connection ends.

- **Lost connections.** Once the server accepted the topics, the client connects again at once
  when the connection is closed or lost. Only when two such connections in a row ended within 5
  seconds, it first waits a random time of up to 1 second. This wait does not grow, however often
  that happens. A server that accepts the topics and then drops every connection at once gets about
  2 attempts per second from each client.
- **Failed attempts.** The client retries every failure, including a refused handshake. It waits a
  random time of up to 1 second, then up to twice as long after each failure, with a limit of 10
  seconds. The waits start again from up to 1 second once a connection worked. A connect callback
  that raises an exception has such waits of its own, however long it took to fail, unless it
  failed because the connection was lost.
- **Silent servers.** If the server does not answer `subscribe` within 120 seconds, or `unsubscribe`
  within 30, the client logs a warning, closes the connection and connects again. While the client
  connects, this counts as a failed attempt. If your server is slower, set the variable
  `WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS` to [more than 120][limits]. If you pass
  `default_response_timeout` to `PubSubClient`, it replaces both limits, and holds for `publish`
  too, which has no limit otherwise.
- **Refusals.** When the server refuses the client, with status 401 or 403 or with close code 1008
  (refused) or 1013 (try again later), the waits grow in the same way, with a limit of 5 seconds.
  Such a close code on a connection that worked for 5 seconds or more, as when a token expires, is
  an ordinary close: the client asks again at once, and has the waits if the server refuses it.
  After status 401 or 403 the wait counts from the start of the attempt, so the time that the
  server took to refuse it is part of the wait. A random wait of up to 1 second always stays, so
  that clients refused together do not come back together. You can [set each of the two
  limits][limits].
- **Configuration errors.** Only an error in the configuration ends the client: an invalid URI, an
  unknown connection option or a missing extra.
- **Your own retries.** `retry_config` takes [Tenacity][tenacity] options for the attempts to
  connect. The error of the last attempt ends the client, and `await client.wait_until_done()`
  raises it. `retry_config=False` makes one attempt. With both, the client still connects again
  after an open connection was closed or lost. The error is `SubscriptionsRefusedError` when the
  server refused the topics that the client subscribes to while it connects.
- **Stopping.** `await client.disconnect()` stops the client in any phase. You can call it twice,
  after a failure and inside a callback. Cancelling the task that runs `client.run(uri)`
  stops the client too.
- **Connect callbacks.** The client is ready once the server accepts its topics. Then the
  `on_connect` callbacks run. The client cancels them if the connection closes, and connects
  again if one of them raises an exception.

### Limit the waits

Three environment variables limit how long the client waits. Each client reads them when it starts,
and logs all three limits in one line of level `INFO`.

| Variable | Default | Range | Longest wait in seconds |
| --- | --- | --- | --- |
| `WS_PUBSUB_MAX_WAIT_SECONDS` | 10 | 1 to 3600 | While the server does not answer, and after a failed connect callback |
| `WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS` | 5 | 1 to 3600 | After a refusal: status 401 or 403, or close code 1008 or 1013 within 5 seconds |
| `WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS` | 120 | 1 to 3600 | For the answer to `subscribe`, on an open connection |

- **Growth.** The first two limits only end the growth of the waits. With 20 they go up to 1, 2, 4,
  8, 16 and then 20 seconds. The third one is the same for every attempt.
- **Slow servers.** After a restart, a server may need long to answer all the clients that return at
  once. Set `WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS` higher than that. A client that gives up asks
  again, which adds to the load.
- **Values.** Fractions such as `7.5` are allowed, and no limit depends on another. An empty
  variable counts as unset. For any other value the client logs a warning and uses the default.
- **Low values.** When a server closes, all its clients try again at once, whatever the limits are.
  With a low first limit they also come back at almost the same moment after an outage.
- **Refused clients.** They try again until the server accepts them. If that is too much load for
  the server, raise the limit after a refusal. A client whose token was repaired then comes back
  later. After close code 1008 or 1013 on a connection that worked for 5 seconds or more there is
  no wait, whatever the limit is. A server that holds back its status 401 or 403 for longer than
  the wait gets the next attempt within 1 second after it.
- **Your own retries.** With `retry_config`, your Tenacity options set the waits between the
  attempts to connect, also after a refused handshake or refused topics. The first two variables
  then hold only for the wait after an open connection ended with a refusal or an error.

## Configure a server

### Set the broker channel

A channel carries **all** topics shared by a group of servers. Choose the same channel and URL
for those servers. Clients still subscribe to individual topics such as `orders.shipped`.
The default channel is named `EventNotifier`. Pass a bridge to use another one.

```python
import os

from fastapi_websocket_pubsub import (
    EventBroadcaster,
    PubSubEndpoint,
    WebSocketRpcEventNotifier,
)

bridge = EventBroadcaster(
    os.environ["BROADCAST_URL"], WebSocketRpcEventNotifier(), channel="orders"
)
endpoint = PubSubEndpoint(broadcaster=bridge)
```

Register this endpoint on the application as above. The endpoint shares the bridge's notifier.
Use a `WebSocketRpcEventNotifier`, the default of an endpoint, so that a slow client doesn't hold
up the others. A plain `EventNotifier` waits for every client.
To serve several endpoints from one notifier, pass the same bridge to each. Two bridges with
one notifier and one channel would send each other's events back to the broker without end.
For a bridge managed separately, use `async with bridge:` or pair each `await bridge.connect()`
with `await bridge.close()` in a `finally` block.

### Handle a broker outage

When the broker goes away, clients stay connected and local events still reach them. The bridge
reconnects with a backoff of up to 5 seconds. It holds the events it could not share, up to
10,000 messages and 64 MiB, and sends them in order 2 to 5 seconds after the reconnect, later
after a longer outage. New events wait with them, because other servers may be reconnecting too.
A broker that cannot be reached when the first client arrives counts as an outage too.

A server can still miss events of other servers:

- events sent just before the others noticed the outage, or beyond the limits above
- events sent before it was back itself, when it took longer than the others, for example
  because its connection attempt hung or its `backoff_max` is higher
- events of a server that has no clients at the time, or a publish-only bridge. These do not
  wait for other servers

So reload in `on_reconnect` what subscribers must not miss:

```python
async def resync():
    # With the ID of the bridge, the event reaches this server's clients only.
    await bridge.notifier.notify("resync", notifier_id=bridge.id)


remove = bridge.on_reconnect(resync)
```

| Name | Use |
| --- | --- |
| `on_disconnect`, `on_reconnect`, `on_give_up` | Register an async callback. Each returns a function that removes it. |
| `is_connected`, `in_gap`, `gap_count` | Whether the bridge is subscribed, is in an outage, and how many outages it had. |
| `is_healthy` | False when clients depend on a reader that gave up. Use it in a health check. |
| `max_retries`, `backoff_min`, `backoff_max` | Limit the attempts and the waits. The default retries forever. |
| `operation_timeout`, `settle_seconds` | Limit each broker call, and set the least wait before the held events are sent. |
| `buffer_size`, `buffer_max_bytes` | Limit the events held in an outage or behind a slow broker. Set either to 0 to hold none. In a burst, up to 4 times as many may wait for the broker, and at least 1,000 events and 4 MiB. The oldest are dropped first. |

A held event can arrive twice when its connection was lost before the broker confirmed it. An
event that the broker refuses, such as a PostgreSQL payload of 8,000 bytes or more, is dropped
with a warning. To filter or observe shared events, subclass `EventBroadcaster` and override
`send_broadcast` or `receive_broadcast`.

### Supply a WebSocket serializer

Configure a [WebSocket RPC][rpc] endpoint first and pass it to `PubSubEndpoint`. This helper
accepts a serializer class implementing the RPC socket interface.

```python
from fastapi_websocket_rpc import WebsocketRPCEndpoint

from fastapi_websocket_pubsub import PubSubEndpoint


def make_endpoint(socket_class):
    rpc = WebsocketRPCEndpoint(serializing_socket_cls=socket_class)
    return PubSubEndpoint(endpoint=rpc)
```

Both peers must agree on the wire format. Use default RPC methods or a subclass of
`RpcEventServerMethods` on the supplied endpoint.

### Refuse topics

A channel restriction checks the topics of every client subscription and publication before it
takes effect. Raise `RpcRefusedError` to close the connection and tell the client why. Any other
exception also refuses the call, with a generic reason. Allow the topics that a client may use,
and refuse all others, `ALL_TOPICS` included.

```python
from fastapi import FastAPI, WebSocket
from fastapi_websocket_rpc import RpcRefusedError

from fastapi_websocket_pubsub import PubSubEndpoint

app = FastAPI()
endpoint = PubSubEndpoint()


async def only_permitted(topics, channel):
    if not set(topics) <= channel.context["permitted"]:
        raise RpcRefusedError("the token does not allow every topic")


endpoint.notifier.add_channel_restriction(only_permitted)


@app.websocket("/pubsub")
async def serve(websocket: WebSocket):
    # Read the permitted topics from credentials that your application verified.
    await endpoint.main_loop(websocket, permitted={"orders.shipped"})
```

A client's `publish` replies when the event is handed to the delivery of every subscribed client
and the callbacks of this server have run. It doesn't confirm that other clients received the
event. With `sync=False` the reply comes right after the checks.

A client's `publish` may name a `notifier_id`, and the subscriber with that ID doesn't get the
event. Subscriber IDs are random by default, so another client doesn't know them. If yours are
not secret, override `publish` in the methods class and refuse the argument.

### Limit the shutdown

Uvicorn waits for open connections before it exits. A client that stopped reading can hold up the
exit until that client goes away. Set a limit in seconds:

```sh
uvicorn server:app --timeout-graceful-shutdown 5
```

### Add your own rules

`PubSubEndpoint` takes the parts that an application may replace. The
[custom server in the tests][custom] uses them together.

| Argument | Use |
| --- | --- |
| `methods_class` | A subclass of `RpcEventServerMethods`, or a callable returning one, to check calls beyond their topics. In an override, get the topics from `parse_topics(topics, self.event_notifier.topic_limits)`, which returns them as a list. |
| `notifier` | A subclass of `WebSocketRpcEventNotifier`. Override `deliver` to observe or change deliveries, and `undelivered` to count what a client that left or fell behind never acknowledged. |
| `delivery_limits` | `DeliveryLimits` for the default notifier. By default a client is closed with status 1013 after 60 seconds without an acknowledgement, or when more than 64 MiB wait for one. |
| `topic_limits` | `TopicLimits` for the default notifier. By default a client may hold 50,000 topics (`max_topics`) of 4,096 characters (`max_length`). A call past a limit closes the connection with status 1008. None turns a limit off. |
| `connection_manager` | A subclass of `ConnectionManager` from `fastapi_websocket_rpc` to track or close client connections. |
| `on_connect`, `on_disconnect` | Lists of async functions called with the RPC channel. After a disconnect, `channel.close_code` and `channel.close_reason` say why. |
| `on_error` | A list of async functions called with the channel and the exception of a failed call. |

`endpoint.publish` and `endpoint.notify` serve the code of this server only. A client's `publish`
goes from the methods class to the notifier. To stop publications for a while, override `publish`
in a subclass of `PubSubEndpoint` **and** in the methods class, where you can return `False` to
drop the event or raise `RpcRefusedError` to close the connection. A channel restriction can refuse
publications too, but it also gets subscriptions and cannot tell the two apart.

## Test a checkout

Development on `master` requires Python 3.11 or later. In a fresh terminal at the repository root,
use the pinned Python version and locked dependencies.

```sh
uv sync --locked --all-extras
uv run --locked --all-extras pytest -q
```

See [examples][examples], [tests][tests] and the underlying [WebSocket RPC library][rpc].
For development, publishing and upgrades, see [Contributing][contributing],
[the changelog][changes] and [the migration guide][migration].
Report vulnerabilities [privately][security]. This project uses the [MIT license][license].

[limits]: #limit-the-waits
[refuse]: #refuse-topics
[custom]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/tests/custom_server.py
[ci]: https://github.com/permitio/fastapi_websocket_pubsub/actions/workflows/tests.yml
[pypi-badge]: https://img.shields.io/pypi/v/fastapi-websocket-pubsub
[pypi]: https://pypi.org/project/fastapi-websocket-pubsub/
[uv]: https://docs.astral.sh/uv/
[examples]: https://github.com/permitio/fastapi_websocket_pubsub/tree/master/examples
[tests]: https://github.com/permitio/fastapi_websocket_pubsub/tree/master/tests
[tenacity]: https://tenacity.readthedocs.io/
[rpc]: https://github.com/permitio/fastapi_websocket_rpc
[contributing]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/CONTRIBUTING.md
[changes]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/CHANGELOG.md
[migration]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/MIGRATION.md
[security]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/SECURITY.md
[license]: https://github.com/permitio/fastapi_websocket_pubsub/blob/master/LICENSE
