"""The MCP extension for events (io.modelcontextprotocol/events), delivered as a stream over stdio: a client that knows it, such as Claude Code,
subscribes once and is told of an edit by itself. What is told comes from the same feed as every other answer; this file only speaks the protocol."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from mcp._method import Method
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import RequestParams
from pydantic import BaseModel, ConfigDict, Field

SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
NOT_FOUND, FAILED, HEARTBEAT_S = -32023, -32603, 30.0
KINDS = {
    "edit.matters": "The user made an edit in KiCad, saved or not, that made a result of the EMC checks worse, better, new or gone, or took one back. Not sent while an edit is "
                    "half finished. Tell the user in one or two sentences what it means for the board, and do nothing else unless they ask.",
    "edit.settled": "The user finished an edit in KiCad, saved or not, and no result of the quick checks changed with it. For somebody who wants a word on every edit: "
                    "one short sentence, or nothing if there is nothing to say. Subscribe only if the user asked to hear about every edit.",
}


class ListParams(RequestParams):
    cursor: str | None = None


class StreamParams(RequestParams):
    name: str
    arguments: dict[str, Any] | None = None
    cursor: str | None = None


class _Params(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    meta: dict[str, Any] = Field(alias="_meta")


class Events(Extension):
    """``attach()``: be ready to tell. ``news(kind, seen)``: waits a while; (text, more to know, seen from now on), the text empty without news."""
    identifier = "io.modelcontextprotocol/events"

    def __init__(self, attach, news) -> None:
        self.attach, self.news = attach, news

    def methods(self):
        return [MethodBinding("events/list", ListParams, self.listed), MethodBinding("events/stream", StreamParams, self.stream)]

    async def listed(self, ctx, params) -> dict:
        return {"resultType": "complete", "events": [
            {"name": n, "description": d, "delivery": ["push"], "inputSchema": {"type": "object", "properties": {}},
             "payloadSchema": {"type": "object", "properties": {"text": {"type": "string"}, "board": {"type": "string"}, "unsaved": {"type": "boolean"}}, "required": ["text"]}} for n, d in KINDS.items()]}

    async def stream(self, ctx, params) -> dict:
        async def say(kind: str, **what) -> None:
            await ctx.session.notify(Method(f"notifications/events/{kind}", _Params), _Params(_meta={SUBSCRIPTION: ctx.request_id}, **what))

        if params.name not in KINDS:
            raise MCPError(NOT_FOUND, f"There is no event {params.name!r}; there are {', '.join(KINDS)}")
        try:
            seen = await self.attach()
        except Exception as e:
            raise MCPError(FAILED, str(e)) from None
        await say("active", cursor=None, truncated=False, heartbeatMs=int(HEARTBEAT_S * 1000))
        last, wrong = time.monotonic(), ""
        while True:  # until the client cancels the request
            try:
                text, more, seen = await self.news(params.name, seen)
                wrong = ""
            except Exception as e:  # the advisor is gone or busy: said once, and tried again
                if str(e) != wrong:
                    wrong, last = str(e), time.monotonic()
                    await say("error", error={"code": FAILED, "message": wrong[:300]})
                await asyncio.sleep(5)
                text = ""
            if text:
                await say("event", eventId=f"{params.name}-{seen}".replace(" ", ""), name=params.name, timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), data={"text": text, **more}, cursor=None)
                last = time.monotonic()
            elif time.monotonic() - last > HEARTBEAT_S / 2:
                await say("heartbeat", cursor=None)
                last = time.monotonic()
