---
name: fastapi-websocket-pubsub-1-migration
description: >-
  Upgrade an application using fastapi-websocket-pubsub 0.x to the published 1.0 series.
  Use when migrating broker extras or diagnosing missing drivers after that upgrade.
---

# Upgrade a Pub/Sub application to 1.0

Read [the migration guide](../../MIGRATION.md). Work in the consuming application and keep the
package import spelled `fastapi_websocket_pubsub`.

1. Locate declarations in project manifests, requirements, constraints and lockfiles. Check
   the version imported by each service. If the application already uses 1.x, focus on
   missing drivers and validation. Avoid downgrading a newer project.
2. Apply **P1** to the application, containers and CI. Identify incompatible Python or
   WebSockets pins. Explain conflicts before changing any runtime shared with other services.
3. Apply **P2** at the direct dependency declaration. Trace `PubSubEndpoint` and
   `EventBroadcaster` construction to identify the backend. Inspect variable names and
   configuration schemas without printing connection strings. If the backend is ambiguous,
   ask which driver is needed. Keep the base dependency for client-only applications.
4. Regenerate the affected lockfile using the project's package manager. Review dependency
   changes, especially shared WebSocket clients. Run the dependency audit and project tests.
5. Apply **P3** with loopback test clients and synthetic events. Exercise the configured test
   broker if available. Never connect to production to verify an upgrade. Report the resolved
   versions, selected extras, changed files, checks run and any untested broker paths.
