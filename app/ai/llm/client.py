"""Groq chat client: the only LLM entry point in the application.

Wraps LangChain's ``ChatGroq`` with what production needs and the SDK does not give us in one place:
bounded concurrency, retry with exponential backoff that honours ``retry-after``, per-request and
stream-idle timeouts, error translation to generic client-safe errors, streaming, tool calling and
structured output with fallbacks. Provider error bodies are logged at most by type/status, never
forwarded (they can echo prompt content).
"""

import asyncio
import json
import logging
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, TypeVar

import groq
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_groq import ChatGroq
from pydantic import BaseModel, ValidationError

from app.ai.llm.errors import (
    LLMBadResponseError,
    LLMError,
    LLMNotConfiguredError,
    LLMRateLimitedError,
    LLMRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
    llm_error,
)
from app.core.config import Settings

log = logging.getLogger(__name__)

T = TypeVar("T")
S = TypeVar("S", bound=BaseModel)

_RETRYABLE = (LLMRateLimitedError, LLMTimeoutError, LLMUnavailableError)


def translate_error(exc: BaseException) -> LLMError:
    """Map any provider/transport exception onto a generic LLMError (details stay in logs)."""
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, (groq.APITimeoutError, asyncio.TimeoutError, TimeoutError)):
        return llm_error(LLMTimeoutError)
    if isinstance(exc, groq.RateLimitError):
        return llm_error(LLMRateLimitedError, retry_after=_retry_after(exc))
    if isinstance(exc, groq.APIConnectionError):
        return llm_error(LLMUnavailableError)
    if isinstance(exc, groq.APIStatusError):
        if exc.status_code in (408, 409, 425, 429) or exc.status_code >= 500:
            return llm_error(LLMUnavailableError if exc.status_code != 429 else LLMRateLimitedError)
        return llm_error(LLMRequestError)
    if isinstance(exc, (ValidationError, json.JSONDecodeError, OutputParserException)):
        return llm_error(LLMBadResponseError)
    return llm_error(LLMUnavailableError)


def _cause_name(exc: BaseException) -> str:
    """Exception type names down the cause chain (never messages: they can echo prompts)."""
    names, cur = [], exc
    while cur is not None and len(names) < 4:
        names.append(type(cur).__name__)
        cur = cur.__cause__ or cur.__context__
    return ">".join(names)


def _retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    value = getattr(response, "headers", {}).get("retry-after") if response is not None else None
    try:
        return max(0.0, float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def _extract_json(text: str) -> Any:
    """Parse a JSON object out of model text (tolerates code fences and leading/trailing prose)."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


class GroqClient:
    def __init__(self, settings: Settings, chat_model: BaseChatModel | None = None) -> None:
        self._s = settings
        self._model = chat_model
        self._sem = asyncio.Semaphore(settings.groq_max_concurrency)
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep  # replaceable in tests

    # --- configuration ---------------------------------------------------------

    @property
    def configured(self) -> bool:
        return self._model is not None or self._s.groq_api_key is not None

    @property
    def model_name(self) -> str:
        return self._s.groq_model

    def chat_model(self) -> BaseChatModel:
        """The underlying LangChain model (used by LangGraph agents and tool binding)."""
        if self._model is None:
            if self._s.groq_api_key is None:
                raise llm_error(LLMNotConfiguredError)
            kwargs: dict[str, Any] = {}
            if self._s.groq_api_base:
                kwargs["groq_api_base"] = self._s.groq_api_base
            self._model = ChatGroq(
                model=self._s.groq_model,
                api_key=self._s.groq_api_key,
                temperature=self._s.groq_temperature,
                max_tokens=self._s.groq_max_tokens,
                request_timeout=self._s.groq_timeout_seconds,
                max_retries=0,  # we own retries (single, observable policy)
                **kwargs,
            )
        return self._model

    async def aclose(self) -> None:
        """Release the HTTP connection pool (best effort)."""
        inner = getattr(getattr(self._model, "async_client", None), "_client", None)
        closer = getattr(inner, "close", None)
        if closer is not None:
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass

    # --- retry core ------------------------------------------------------------

    async def _with_retries(self, op: Callable[[], Awaitable[T]]) -> T:
        attempts = self._s.groq_max_retries + 1
        for attempt in range(attempts):
            try:
                async with self._sem:
                    return await asyncio.wait_for(op(), timeout=self._s.groq_timeout_seconds * 2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - translated below
                err = translate_error(exc)
                if not isinstance(err, _RETRYABLE) or attempt == attempts - 1:
                    log.warning("groq call failed (%s: %s)", _cause_name(exc), err.extensions["code"])
                    raise err from None
                hinted = _retry_after(exc)
                backoff = min(self._s.groq_backoff_max_seconds, self._s.groq_backoff_base_seconds * 2**attempt)
                delay = min(self._s.groq_backoff_max_seconds, hinted) if hinted is not None else backoff * random.uniform(0.5, 1.0)
                log.info("groq call retrying in %.2fs (attempt %d/%d, %s)", delay, attempt + 1, attempts - 1, _cause_name(exc))
                await self._sleep(delay)
        raise llm_error(LLMUnavailableError)  # pragma: no cover

    # --- public API ------------------------------------------------------------

    async def invoke(self, messages: Sequence[BaseMessage], *, tools: Sequence[Any] | None = None, tool_choice: str | None = None) -> AIMessage:
        """One chat completion. With ``tools`` the model may answer with ``tool_calls``."""
        model = self.chat_model()
        if tools:
            kw = {"tool_choice": tool_choice} if tool_choice else {}
            model = model.bind_tools(list(tools), **kw)
        result = await self._with_retries(lambda: model.ainvoke(list(messages)))
        if not isinstance(result, AIMessage):  # pragma: no cover - defensive
            raise llm_error(LLMBadResponseError)
        return result

    async def complete(self, system: str, user: str) -> str:
        msg = await self.invoke([SystemMessage(system), HumanMessage(user)])
        return _text(msg)

    async def stream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[str]:
        """Yield text deltas. Retries only before the first token; a stalled stream times out."""
        model = self.chat_model()
        attempts = self._s.groq_max_retries + 1
        for attempt in range(attempts):
            started = False
            try:
                async with self._sem:
                    it = model.astream(list(messages)).__aiter__()
                    while True:
                        try:
                            chunk = await asyncio.wait_for(it.__anext__(), timeout=self._s.groq_stream_idle_seconds)
                        except StopAsyncIteration:
                            return
                        text = _text(chunk)
                        if text:
                            started = True
                            yield text
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                err = translate_error(exc)
                if started or not isinstance(err, _RETRYABLE) or attempt == attempts - 1:
                    log.warning("groq stream failed (%s: %s)", type(exc).__name__, err.extensions["code"])
                    raise err from None
                hinted = _retry_after(exc)
                delay = min(self._s.groq_backoff_max_seconds, hinted if hinted is not None else self._s.groq_backoff_base_seconds * 2**attempt)
                await self._sleep(delay)

    async def structured(self, messages: Sequence[BaseMessage], schema: type[S]) -> S:
        """Return a validated ``schema`` instance.

        Strategy (``groq_structured_method=auto``): native JSON-schema mode, then function calling,
        then plain-JSON parsing with one repair round trip. Validation failures are fed back to the
        model once before giving up.
        """
        method = self._s.groq_structured_method
        order = ["json_schema", "function_calling", "plain"] if method == "auto" else [method, "plain"]
        last: LLMError | None = None
        for strategy in order:
            try:
                return await self._structured_with(strategy, list(messages), schema)
            except LLMRequestError as exc:  # provider rejects this mode for this model -> next mode
                last = exc
            except LLMBadResponseError as exc:
                last = exc
        assert last is not None
        raise last

    async def _structured_with(self, strategy: str, messages: list[BaseMessage], schema: type[S]) -> S:
        if strategy == "plain":
            return await self._plain_json(messages, schema)
        model = self.chat_model().with_structured_output(schema, method=strategy)
        try:
            out = await self._with_retries(lambda: model.ainvoke(messages))
        except LLMError:
            raise
        if isinstance(out, schema):
            return out
        try:
            return schema.model_validate(out)
        except ValidationError as exc:
            raise llm_error(LLMBadResponseError) from exc

    async def _plain_json(self, messages: list[BaseMessage], schema: type[S]) -> S:
        instructions = (
            "Respond with ONLY a JSON object (no prose, no code fences) matching this JSON schema:\n"
            + json.dumps(schema.model_json_schema())
        )
        convo: list[BaseMessage] = [*messages, SystemMessage(instructions)]
        error_note = ""
        for _ in range(2):  # initial attempt + one repair
            reply = await self.invoke(convo)
            text = _text(reply)
            try:
                return schema.model_validate(_extract_json(text))
            except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                error_note = type(exc).__name__
                convo = [*convo, reply, HumanMessage("That was not valid for the schema. Reply again with ONLY the corrected JSON object.")]
        log.warning("structured output failed after repair (%s)", error_note)
        raise llm_error(LLMBadResponseError)


def _text(msg: BaseMessage) -> str:
    content = msg.content
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
