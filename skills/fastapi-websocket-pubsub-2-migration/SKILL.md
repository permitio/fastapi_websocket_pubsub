---
name: fastapi-websocket-pubsub-2-migration
description: >-
  Upgrade an application using fastapi-websocket-pubsub 1.x or 0.x to 2.0. Use when moving to 2.0,
  or when after that upgrade calls raise TypeError, RpcChannelClosedException or
  SubscriptionsRefusedError, clients are closed with status 1008 or 1013, or a notifier subclass no
  longer sees deliveries.
---

# Upgrade a Pub/Sub application to 2.0

Read [the migration guide](../../MIGRATION.md). The numbers below are its steps. Work in the
consuming application. The import stays `fastapi_websocket_pubsub`.

1. Find the version that each service resolves, in manifests, constraints, lockfiles and images.
   From 0.x, apply **P1** to **P3** of the guide too, but require `>=2.0,<3` and the same extras.
2. Apply **step 1**. List pins of Python, FastAPI, Pydantic, `websockets`, `fastapi-websocket-rpc`
   and `permit-broadcaster` that conflict, and explain them before you change a runtime that other
   services share.
3. Find the code to read. Search the application and its tests, then open each match.

   ```sh
   grep -rnE --include='*.py' \
     'PubSubClient|PubSubEndpoint|EventNotifier|EventBroadcaster|RpcEvent(Server|Client)Methods' .
   grep -rnE --include='*.py' \
     'fastapi_websocket_pubsub\.util|callback_subscribers|trigger_callback|\.endpoint\.manager' .
   grep -rnE --include='*.py' 'retry_config|add_channel_restriction|register_(un)?subscribe_event' .
   ```

4. Apply **step 2** to every match. Check positional arguments against its first table. Replace
   private attributes of the library, whose names start with an underscore, by the public names.
5. Decide which of **steps 3 to 8** apply, by the table at the top of the guide. For each one,
   compare what the application relies on with the new behavior. Ask the owner before you choose for
   them in these cases:
   - The application relied on an error after a handshake refused with 401 or 403.
   - It treats `publish` as proof that a client received the event.
   - Its clients may be silent for more than 60 seconds while they handle one event.
   - It has its own reconnects or buffers around the broadcaster.
6. Regenerate the lockfile with the project's package manager, and review the changed dependencies.
   Run the dependency audit, the type checker and the project tests.
7. Test with loopback clients and synthetic events: subscribe, publish and unsubscribe, a refused
   topic, a reconnect after the server restarts, and `disconnect()`. With a broadcaster, use a test
   broker, stop it, publish, start it again and check that the event arrives on another server.
   Never connect to production to verify an upgrade, and never print connection strings.

Report the resolved versions, the steps applied and skipped with the reason, changed files, checks
run, open questions for the owner, and what you could not test.
