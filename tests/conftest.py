"""Run a local WebSocket server on an OS-assigned loopback port for each scenario."""

import asyncio
import socket
from typing import TYPE_CHECKING

import pytest
import uvicorn
from fastapi import FastAPI

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture(autouse=True)
async def _no_leftovers() -> "AsyncIterator[None]":
    """Fail a test that leaves a task running, or an error that nobody looked at."""
    errors: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, error: errors.append(error))
    yield
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:
        _, others = await asyncio.wait(others, timeout=2)
    assert not others
    assert not errors


@pytest.fixture
def app() -> FastAPI:
    return FastAPI()


@pytest.fixture
async def uri(app: FastAPI) -> "AsyncIterator[str]":
    config = uvicorn.Config(
        app, ws="websockets-sansio", lifespan="off", log_config=None, timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("Server exited before binding its socket")
                    await asyncio.sleep(0.01)
            yield f"ws://127.0.0.1:{port}/pubsub"
        finally:
            server.should_exit = True
            await task
