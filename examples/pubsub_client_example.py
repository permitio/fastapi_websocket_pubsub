"""Listen to either example server until the final event arrives."""

import asyncio
import os

from fastapi_websocket_pubsub import PubSubClient


async def main() -> None:
    """Subscribe to three topics and leave the connection on the last one."""
    finished = asyncio.Event()

    async def on_event(topic: str, data: object) -> None:
        print(f"Received {topic} with data {data}")
        if topic == "steel":
            finished.set()

    port = int(os.getenv("PORT", "8000"))
    async with PubSubClient(
        ["guns", "germs"], on_event, server_uri=f"ws://127.0.0.1:{port}/pubsub"
    ) as client:
        await client.wait_until_ready()
        await client.subscribe("steel", on_event)
        print(f"Listening. Visit http://127.0.0.1:{port}/trigger")
        await finished.wait()


if __name__ == "__main__":
    asyncio.run(main())
