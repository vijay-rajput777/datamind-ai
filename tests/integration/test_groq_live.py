"""Hits the real Groq API. Skipped unless GROQ_API_KEY is set (never required for CI)."""

import os

import pytest
from pydantic import BaseModel

from app.ai.llm.client import GroqClient
from tests.conftest import make_settings

pytestmark = pytest.mark.skipif(not os.getenv("GROQ_API_KEY"), reason="GROQ_API_KEY not set")


class Capital(BaseModel):
    country: str
    capital: str


def live() -> GroqClient:
    kw = {"groq_model": os.environ["GROQ_MODEL"]} if os.getenv("GROQ_MODEL") else {}
    return GroqClient(make_settings(groq_api_key=os.environ["GROQ_API_KEY"], **kw))


async def test_live_completion_and_structured_output():
    llm = live()
    assert "paris" in (await llm.complete("Answer in one word.", "Capital of France?")).lower()
    out = await llm.structured([("user", "What is the capital of Japan?")], Capital)
    assert out.capital.lower() == "tokyo"
    await llm.aclose()


async def test_live_streaming():
    llm = live()
    text = "".join([c async for c in llm.stream([("user", "Count from 1 to 5, separated by spaces.")])])
    assert "5" in text
    await llm.aclose()
