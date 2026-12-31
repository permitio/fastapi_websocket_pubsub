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


@pytest.fixture(autouse=True)
def _default_waits(_no_leftovers: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the variables of the developer's own environment out of the tests.

    The order undoes all patches before the wait for leftovers, which needs a clock that runs.
    """
    monkeypatch.delenv("WS_PUBSUB_MAX_WAIT_SECONDS", raising=False)
    monkeypatch.delenv("WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS", raising=False)
    monkeypatch.delenv("WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS", raising=False)


@pytest.fixture
def app() -> FastAPI:
    return FastAPI()


@pytest.fixture
async def uri(app: FastAPI) -> "AsyncIterator[str]":
    # Server.serve does the same, but polls for its end, which takes 0.2 s in every test.
    config = uvicorn.Config(app, ws="websockets-sansio", lifespan="off", log_config=None)
    config.load()
    server = uvicorn.Server(config)
    server.lifespan = config.lifespan_class(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        await server.startup(sockets=[listener])
        yield f"ws://127.0.0.1:{listener.getsockname()[1]}/pubsub"
        for listening in server.servers:
            listening.close()
        for connection in server.server_state.connections.copy():
            connection.shutdown()
        async with asyncio.timeout(5):
            await asyncio.gather(*server.server_state.tasks)
            for listening in server.servers:
                await listening.wait_closed()
