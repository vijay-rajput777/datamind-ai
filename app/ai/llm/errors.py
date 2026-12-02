"""LLM errors. Client-facing messages are generic: provider error bodies can echo prompts
(which may contain schema or document text) and must never be forwarded."""

from app.core.errors import DataMindError


class LLMError(DataMindError):
    code = "LLM_ERROR"


class LLMNotConfiguredError(LLMError):
    code = "LLM_NOT_CONFIGURED"


class LLMRateLimitedError(LLMError):
    code = "LLM_RATE_LIMITED"
    retryable = True


class LLMTimeoutError(LLMError):
    code = "LLM_TIMEOUT"
    retryable = True


class LLMUnavailableError(LLMError):
    code = "LLM_UNAVAILABLE"
    retryable = True


class LLMBadResponseError(LLMError):
    """The model answered but not in the required shape (after repair attempts)."""

    code = "LLM_BAD_RESPONSE"
    retryable = True


class LLMRequestError(LLMError):
    """The provider rejected the request itself (auth, model name, payload). Not retryable."""

    code = "LLM_REQUEST_REJECTED"


MESSAGES = {
    LLMNotConfiguredError: "The AI model is not configured on this server.",
    LLMRateLimitedError: "The AI provider is rate limiting requests. Please try again shortly.",
    LLMTimeoutError: "The AI provider took too long to respond.",
    LLMUnavailableError: "The AI provider is temporarily unavailable.",
    LLMBadResponseError: "The AI model returned an unusable response.",
    LLMRequestError: "The AI request was rejected by the provider.",
}


def llm_error(cls: type[LLMError], **extra) -> LLMError:
    return cls(MESSAGES[cls], **extra)
