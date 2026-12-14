"""The request transaction commits before the response is sent (read-your-writes).

FastAPI exits a ``yield`` dependency with the default ``"request"`` scope only after the response has started, so
a client could act on a ``201`` and read its own write before the commit. Found by the M9 break-glass e2e test.

No ``from __future__ import annotations`` here: FastAPI must resolve the locally defined dependency.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any, get_args

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from factorypulse.api.deps import CtxDep


def test_ctx_dependency_is_function_scoped() -> None:
    marker = get_args(CtxDep)[1]
    assert marker.scope == "function"


def test_function_scope_exits_before_the_response_starts() -> None:
    events: list[str] = []

    async def dep() -> AsyncIterator[int]:
        yield 1
        events.append("commit")

    app = FastAPI()

    @app.post("/")
    async def create(_: Annotated[int, Depends(dep, scope="function")]) -> dict[str, str]:
        return {}

    async def recording(scope: Any, receive: Any, send: Any) -> None:
        async def send_and_record(message: Any) -> None:
            if message["type"] == "http.response.start":
                events.append("response")
            await send(message)

        await app(scope, receive, send_and_record)

    async def call() -> None:
        async with AsyncClient(transport=ASGITransport(app=recording), base_url="http://test") as client:
            await client.post("/")

    asyncio.run(call())
    assert events == ["commit", "response"]
