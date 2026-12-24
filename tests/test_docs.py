"""Run the examples and the code of the README as a reader does."""

import asyncio
import re
import runpy
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import requests

if TYPE_CHECKING:
    from fastapi import FastAPI

ROOT = Path(__file__).parent.parent


@pytest.fixture
def readme_blocks(tmp_path: Path) -> list[Path]:
    """Write each Python block of the README to a file."""
    paths = []
    for block in re.findall(r"```python\n(.*?)```", (ROOT / "README.md").read_text(), re.DOTALL):
        path = tmp_path / f"block{len(paths)}.py"
        path.write_text(block)
        paths.append(path)
    return paths


async def run_client(
    path: Path, ready: str, request: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> str:
    """Run a client script, send the request once it is ready and return what it printed."""
    script = asyncio.create_task(asyncio.to_thread(runpy.run_path, str(path), run_name="__main__"))
    printed = ""
    async with asyncio.timeout(10):
        while ready not in printed:
            if script.done():
                await script
            await asyncio.sleep(0.01)
            printed += capsys.readouterr().out
        response = await asyncio.to_thread(requests.request, *request, timeout=4)
        response.raise_for_status()
        await script
    return printed + capsys.readouterr().out


@pytest.mark.parametrize("server", ["pubsub_server_example", "pubsub_broadcaster_server_example"])
async def test_examples(
    app: "FastAPI",
    uri: str,
    server: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BROADCAST_URL", "memory://")
    app.mount("/", runpy.run_path(str(ROOT / f"examples/{server}.py"))["app"])
    address = uri.removeprefix("ws://").removesuffix("/pubsub")
    monkeypatch.setenv("PORT", address.rpartition(":")[2])
    trigger = ("GET", f"http://{address}/trigger")
    client = ROOT / "examples/pubsub_client_example.py"
    printed = await run_client(client, "Listening", trigger, capsys)
    assert "Received guns with data None" in printed
    assert printed.endswith("Received steel with data {'author': 'Jared Diamond'}\n")


async def test_readme_quick_start(
    app: "FastAPI", uri: str, readme_blocks: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    server, client = readme_blocks[:2]
    app.mount("/", runpy.run_path(str(server))["app"])
    address = uri.removeprefix("ws://").removesuffix("/pubsub")
    client.write_text(client.read_text().replace("127.0.0.1:8000", address))
    ship = ("POST", f"http://{address}/ship/42")
    assert await run_client(client, "Ready", ship, capsys) == (
        "Ready\norders.shipped {'order_id': 42}\n"
    )


async def test_other_readme_code_runs(
    readme_blocks: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BROADCAST_URL", "memory://")
    names: dict[str, object] = {}
    # A later block may use the names of an earlier one.
    for block in readme_blocks[2:]:
        names |= runpy.run_path(str(block), init_globals=names)
    assert {"bridge", "remove", "make_endpoint", "serve"} <= names.keys()
