import asyncio

import pytest

from limina.tracer import LiminaMonitor


@pytest.fixture
def monitor():
    m = LiminaMonitor(api_key="test-key")
    sent = []
    m._send_to_cloud_async = lambda payload: sent.append(payload)
    m.sent = sent
    yield m
    m.close()


def _agent_text(monitor):
    nodes = monitor.sent[0][0]["nodes"]
    return [n for n in nodes if n["type"] == "agent"][0]["text"]


def test_sync_normal_return(monitor):
    @monitor.trace()
    def agent(q):
        return "ok"

    assert agent("hi") == "ok"
    assert _agent_text(monitor) == "ok"


def test_sync_exception_unchanged(monitor):
    @monitor.trace()
    def agent(q):
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        agent("hi")
    assert _agent_text(monitor) == "EXECUTION_ERROR: boom"


def test_sync_keyboard_interrupt_propagates(monitor):
    @monitor.trace()
    def agent(q):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        agent("hi")
    assert _agent_text(monitor) == "EXECUTION_INTERRUPTED"


def test_async_normal_return(monitor):
    @monitor.trace()
    async def agent(q):
        return "ok"

    assert asyncio.run(agent("hi")) == "ok"
    assert _agent_text(monitor) == "ok"


def test_async_exception_unchanged(monitor):
    @monitor.trace()
    async def agent(q):
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        asyncio.run(agent("hi"))
    assert _agent_text(monitor) == "EXECUTION_ERROR: boom"


def test_async_cancelled_error_propagates(monitor):
    @monitor.trace()
    async def agent(q):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent("hi"))
    assert _agent_text(monitor) == "EXECUTION_INTERRUPTED"
