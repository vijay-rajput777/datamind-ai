"""A real HTTP server speaking Groq's OpenAI-compatible chat API, for exercising the real client.

The production code (ChatGroq -> groq SDK -> httpx) talks to it over a socket exactly as it would
to api.groq.com. Responses are scripted per test; every request is recorded for assertions.
"""

import json
import socket
import threading
import time
from collections import deque

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route


def completion(content: str | None = None, tool_calls: list[dict] | None = None, model: str = "fake-model") -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = [
            {"id": f"call_{i}", "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
            for i, c in enumerate(tool_calls)
        ]
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class Reply:
    """status/body/headers for one scripted response. `delay` simulates a slow provider."""

    def __init__(self, body=None, status: int = 200, headers: dict | None = None, delay: float = 0.0, stream_stall: float = 0.0):
        self.body, self.status, self.headers, self.delay, self.stream_stall = body, status, headers or {}, delay, stream_stall


class FakeGroq:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self._script: deque[Reply] = deque()
        self.fallback: Reply | None = None
        self.responder = None  # callable(payload) -> Reply | None, consulted when the script is empty
        app = Starlette(routes=[Route("/openai/v1/chat/completions", self._handle, methods=["POST"])])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="critical"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FakeGroq":
        self._thread.start()
        deadline = time.time() + 10
        while not self._server.started:
            if time.time() > deadline:
                raise RuntimeError("fake groq did not start")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)

    def reset(self) -> None:
        self.requests.clear()
        self.headers.clear()
        self._script.clear()
        self.fallback = None
        self.responder = None

    def script(self, *replies: Reply) -> None:
        self._script.extend(replies)

    async def _handle(self, request: Request):
        payload = await request.json()
        self.requests.append(payload)
        self.headers.append(dict(request.headers))
        reply = self._script.popleft() if self._script else (self.responder(payload) if self.responder else None) or self.fallback
        if reply is None:
            return JSONResponse({"error": {"message": "no scripted reply"}}, status_code=500)
        if reply.delay:
            import asyncio

            await asyncio.sleep(reply.delay)
        if reply.status != 200:
            return JSONResponse(reply.body or {"error": {"message": "boom SECRET-PROMPT-ECHO"}}, status_code=reply.status, headers=reply.headers)
        if payload.get("stream"):
            return StreamingResponse(self._sse(reply), media_type="text/event-stream")
        return JSONResponse(reply.body, headers=reply.headers)

    async def _sse(self, reply: Reply):
        import asyncio

        text = reply.body["choices"][0]["message"].get("content") or ""
        pieces = [text[i : i + 4] for i in range(0, len(text), 4)] or [""]
        for n, piece in enumerate(pieces):
            if reply.stream_stall and n == 1:
                await asyncio.sleep(reply.stream_stall)
            chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake-model",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": piece}, "finish_reason": None}]}
            yield f"data: {json.dumps(chunk)}\n\n"
        done = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "fake-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(done)}\n\n"
        yield "data: [DONE]\n\n"
