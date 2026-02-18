"""Integration tests for CDPClient over port and pipe transports.

Every test in this module receives a ``client`` fixture that is parameterized
over both transport types (WebSocket via ``--remote-debugging-port`` and pipe
via ``--remote-debugging-pipe`` / ``--remote-debugging-io-pipes``).  Pytest
runs each test twice — once per transport.
"""

from __future__ import annotations

import asyncio

import pytest

from cdp_use import CDPClient
from tests.conftest import attach_to_page


@pytest.mark.timeout(30)
async def test_browser_get_version(client: CDPClient):
    result = await client.send_raw("Browser.getVersion")
    assert "protocolVersion" in result
    assert "product" in result
    assert "userAgent" in result


@pytest.mark.timeout(30)
async def test_page_navigate(client: CDPClient):
    session_id = await attach_to_page(client)
    result = await client.send_raw(
        "Page.navigate", {"url": "about:blank"}, session_id=session_id,
    )
    assert "frameId" in result


@pytest.mark.timeout(30)
async def test_runtime_evaluate(client: CDPClient):
    session_id = await attach_to_page(client)
    result = await client.send_raw(
        "Runtime.evaluate",
        {"expression": "1+1", "returnByValue": True},
        session_id=session_id,
    )
    assert result["result"]["value"] == 2


@pytest.mark.timeout(30)
async def test_event_handling(client: CDPClient):
    session_id = await attach_to_page(client)

    event_fired = asyncio.Event()

    async def on_load(params, sid):
        event_fired.set()

    client.register.Page.loadEventFired(on_load)
    await client.send_raw("Page.enable", session_id=session_id)
    await client.send_raw(
        "Page.navigate", {"url": "about:blank"}, session_id=session_id,
    )
    await asyncio.wait_for(event_fired.wait(), timeout=10)
