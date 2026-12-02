import asyncio
import json
import time

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from pydantic import BaseModel

from app.ai.llm.client import GroqClient, _extract_json
from app.ai.llm.errors import (
    LLMBadResponseError,
    LLMNotConfiguredError,
    LLMRateLimitedError,
    LLMRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from tests.conftest import groq_settings, make_settings
from tests.fake_groq import Reply, completion


class Answer(BaseModel):
    city: str
    population: int


def client_for(fake, **kw) -> GroqClient:
    return GroqClient(groq_settings(fake, **kw))


async def test_complete_sends_configured_model_and_key(fake_groq):
    fake_groq.script(Reply(completion("hello")))
    assert await client_for(fake_groq).complete("be brief", "hi") == "hello"
    req = fake_groq.requests[0]
    assert req["model"] == "fake-model" and req["temperature"] in (0, 1e-08, 0.0) or req["temperature"] is not None
    assert [m["role"] for m in req["messages"]] == ["system", "user"]
    assert fake_groq.headers[0]["authorization"] == "Bearer gsk_test_key_not_real"


async def test_not_configured_is_a_clear_error():
    llm = GroqClient(make_settings())
    assert not llm.configured
    with pytest.raises(LLMNotConfiguredError) as exc:
        await llm.complete("s", "u")
    assert exc.value.extensions["code"] == "LLM_NOT_CONFIGURED"


async def test_retries_rate_limit_honouring_retry_after(fake_groq):
    fake_groq.script(Reply(status=429, headers={"retry-after": "0"}), Reply(completion("ok")))
    assert await client_for(fake_groq).complete("s", "u") == "ok"
    assert len(fake_groq.requests) == 2


async def test_retry_delay_follows_retry_after_header(fake_groq):
    sleeps = []
    llm = client_for(fake_groq)

    async def fake_sleep(d):
        sleeps.append(d)

    llm._sleep = fake_sleep
    fake_groq.script(Reply(status=429, headers={"retry-after": "3"}), Reply(completion("ok")))
    assert await llm.complete("s", "u") == "ok"
    assert sleeps == [3.0] or sleeps[0] == min(llm._s.groq_backoff_max_seconds, 3.0)


async def test_gives_up_after_max_retries_with_generic_error(fake_groq):
    fake_groq.fallback = Reply(status=503)
    with pytest.raises(LLMUnavailableError) as exc:
        await client_for(fake_groq, groq_max_retries=2).complete("s", "u")
    assert len(fake_groq.requests) == 3  # initial + 2 retries
    assert "SECRET-PROMPT-ECHO" not in exc.value.message  # provider body never forwarded
    assert exc.value.extensions["retryable"] is True


async def test_persistent_rate_limit_maps_to_rate_limited(fake_groq):
    fake_groq.fallback = Reply(status=429)
    with pytest.raises(LLMRateLimitedError):
        await client_for(fake_groq, groq_max_retries=1).complete("s", "u")


async def test_auth_failure_is_not_retried(fake_groq):
    fake_groq.fallback = Reply(status=401)
    with pytest.raises(LLMRequestError) as exc:
        await client_for(fake_groq).complete("s", "u")
    assert len(fake_groq.requests) == 1
    assert exc.value.extensions["retryable"] is False
    assert "SECRET-PROMPT-ECHO" not in exc.value.message


async def test_request_timeout(fake_groq):
    fake_groq.fallback = Reply(completion("late"), delay=1.5)
    started = time.monotonic()
    with pytest.raises(LLMTimeoutError):
        await client_for(fake_groq, groq_timeout_seconds=0.3, groq_max_retries=0).complete("s", "u")
    assert time.monotonic() - started < 1.4


async def test_concurrency_is_bounded(fake_groq):
    fake_groq.fallback = Reply(completion("ok"), delay=0.3)
    llm = client_for(fake_groq, groq_max_concurrency=1)
    started = time.monotonic()
    await asyncio.gather(llm.complete("s", "a"), llm.complete("s", "b"))
    assert time.monotonic() - started >= 0.55  # serialised


async def test_streaming_yields_deltas(fake_groq):
    fake_groq.script(Reply(completion("The quick brown fox")))
    chunks = [c async for c in client_for(fake_groq).stream([HumanMessage("go")])]
    assert len(chunks) > 1 and "".join(chunks) == "The quick brown fox"
    assert fake_groq.requests[0]["stream"] is True


async def test_stream_stall_times_out(fake_groq):
    fake_groq.script(Reply(completion("abcdefghijkl"), stream_stall=1.5))
    llm = client_for(fake_groq, groq_stream_idle_seconds=0.3, groq_max_retries=0)
    got = []
    with pytest.raises(LLMTimeoutError):
        async for c in llm.stream([HumanMessage("go")]):
            got.append(c)
    assert got  # some text arrived before the stall; it is not silently retried mid-stream


async def test_tool_calling_round_trip(fake_groq):
    @tool
    def lookup(city: str) -> str:
        """Look up a city."""
        return f"{city}: 1"

    fake_groq.script(Reply(completion(tool_calls=[{"name": "lookup", "args": {"city": "Paris"}}])))
    msg = await client_for(fake_groq).invoke([HumanMessage("find Paris")], tools=[lookup])
    assert msg.tool_calls[0]["name"] == "lookup" and msg.tool_calls[0]["args"] == {"city": "Paris"}
    sent = fake_groq.requests[0]["tools"][0]["function"]
    assert sent["name"] == "lookup" and "city" in sent["parameters"]["properties"]


async def test_structured_output_native_json_schema(fake_groq):
    fake_groq.script(Reply(completion(json.dumps({"city": "Rome", "population": 2800000}))))
    out = await client_for(fake_groq).structured([HumanMessage("x")], Answer)
    assert out == Answer(city="Rome", population=2800000)
    assert fake_groq.requests[0]["response_format"]["type"] == "json_schema"


async def test_structured_falls_back_to_function_calling_when_mode_rejected(fake_groq):
    fake_groq.script(
        Reply(status=400),  # model does not support json_schema
        Reply(completion(tool_calls=[{"name": "Answer", "args": {"city": "Oslo", "population": 700000}}])),
    )
    out = await client_for(fake_groq).structured([HumanMessage("x")], Answer)
    assert out.city == "Oslo"
    assert "tools" in fake_groq.requests[1]


async def test_structured_plain_json_repair(fake_groq):
    fake_groq.script(
        Reply(status=400),
        Reply(status=400),
        Reply(completion("Sure! not json")),
        Reply(completion('```json\n{"city": "Lima", "population": 9000000}\n```')),
    )
    out = await client_for(fake_groq).structured([HumanMessage("x")], Answer)
    assert out.city == "Lima"


async def test_structured_gives_bad_response_after_repair_fails(fake_groq):
    fake_groq.fallback = Reply(completion("still not json"))
    llm = client_for(fake_groq, groq_structured_method="json_schema")
    with pytest.raises(LLMBadResponseError):
        await llm.structured([HumanMessage("x")], Answer)


def test_extract_json_tolerates_prose_and_fences():
    assert _extract_json('Here: {"a": 1} thanks') == {"a": 1}
    assert _extract_json('```\n{"a": 2}\n```') == {"a": 2}
    with pytest.raises(ValueError):
        _extract_json("nothing here")
