# Migrating from 0.x to 1.0

These changes apply to the [published 1.0 series][history]. For an agent-assisted upgrade, use
[the 1.0 migration skill][skill].

## P1. Check Python and WebSockets

The 1.0 releases require Python 3.9 or later and `websockets` 14 or later. Check application
manifests, server images and CI before refreshing the lockfile. A project pinned to Python 3.8
may still resolve an older 0.x release. Check the actual environment after installing.

```sh
uv pip show fastapi-websocket-pubsub
```

## P2. Choose broker drivers

The 0.3 releases installed all broker drivers. In 1.0, single-process applications can keep
the base requirement. A server passing a broadcaster URL must select the corresponding extra.

| Broker | Requirement for the 1.0 series |
| --- | --- |
| Redis | `fastapi-websocket-pubsub[redis]>=1.0,<1.1` |
| PostgreSQL | `fastapi-websocket-pubsub[postgres]>=1.0,<1.1` |
| Kafka | `fastapi-websocket-pubsub[kafka]>=1.0,<1.1` |
| Multiple drivers | `fastapi-websocket-pubsub[all]>=1.0,<1.1` |

Install the extra on every participating worker. Start two workers with a test broker, subscribe
on one, publish through the other, and check that the subscriber receives the expected message.

## P3. Check subscriptions and logging

Keep the `fastapi_websocket_pubsub` import. Await readiness before publishing. A client callback
accepts both `topic` and `data` keywords. The 1.0.1 client can unsubscribe while connected.
Payload logs moved to debug level. Use a synthetic event in tests and avoid enabling debug logs
on sensitive topics.

## Working from source

The current checkout requires Python 3.11 or newer and Pydantic 2. Check
[`pyproject.toml`](pyproject.toml) for dependency bounds. Pass client connection hooks,
`server_uri`, endpoint remote ID and disconnect options as keyword arguments. Use
[the development setup](CONTRIBUTING.md) and test your application against that environment.

## Subscriptions and delivery

- A subscriber holds each topic once. Subscribing again with the same callback, or again from
  the same client connection, returns the subscription held before, and a published event
  arrives once. Two different callbacks of server code under one subscriber ID are both kept.
- `EventNotifier.unsubscribe` skips topics the subscriber does not hold and leaves the caller's
  list unchanged. With no topics given, unsubscribe hooks get the topics that this subscriber
  held, where 1.0.1 passed every topic of the notifier.
- `WebSocketRpcEventNotifier`, the default of an endpoint, hands an event to each client
  connection and does not wait for the client. `publish` returns once callbacks of server code
  ended, so it no longer tells that a client got the event. Each client gets events in publish
  order, with the data as it was at the time of the publish. With a plain `EventNotifier`,
  `publish` waits for the clients.
- A client that falls too far behind is closed with status 1013 and unsubscribed. It should
  connect again and catch up. Pass `WebSocketRpcEventNotifier(DeliveryLimits(...))` to change
  the limits: `reply_timeout` (60 seconds without any acknowledgement while events are
  pending), `max_pending_bytes` (64 MiB) and `max_pending` (no limit). None disables a limit.
- A notifier subclass can use `restrict`, `topics_of` and `forget`, and override `deliver` to
  observe or change each delivery. `callback_subscribers` is gone; override `deliver` instead.

[history]: https://pypi.org/project/fastapi-websocket-pubsub/#history
[skill]: skills/fastapi-websocket-pubsub-1-migration/SKILL.md
