"""Reading text out of Anthropic chat-model responses (DEE-72).

On the 5.5 models a message's content can be a list of blocks (thinking +
text) instead of a str, and a response can end with stop_reason "refusal"
with little or no content. Every site that reads model text goes through
this module. It imports no app module so anything can depend on it.
"""

from __future__ import annotations

from typing import Any, Type, TypeVar

from pydantic import BaseModel

LLM_REFUSAL_MESSAGE = (
    "I'm not able to help with this request. Please try rephrasing your question."
)
LLM_EMPTY_MESSAGE = (
    "I wasn't able to generate an answer this time. Please try again in a moment."
)
INCOMPLETE_ANSWER_NOTICE = (
    "\n\nNote: the answer above could not be completed and should not be relied on."
)

_T = TypeVar("_T", bound=BaseModel)


class LLMNoAnswerError(RuntimeError):
    """The model returned no usable answer."""


class LLMRefusalError(LLMNoAnswerError):
    """The model stopped with stop_reason == "refusal"."""


class LLMEmptyResponseError(LLMNoAnswerError):
    """The model returned no text."""


def _text_from_block(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        if block.get("type", "text") == "text":
            text = block.get("text")
            return text if isinstance(text, str) else ""
        return ""
    if getattr(block, "type", None) == "text":
        text = getattr(block, "text", None)
        return text if isinstance(text, str) else ""
    return ""


def extract_text(value: Any) -> str:
    """Return the text of a str, a block list, or a message/chunk.

    Only text blocks count (thinking, tool_use and other blocks are skipped);
    pieces are joined with no separator. Never strips. Anything else
    (None, a MagicMock content, an unknown object) gives "".
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_text_from_block(block) for block in value)
    if isinstance(value, dict):
        return _text_from_block(value)
    content = getattr(value, "content", None)
    if isinstance(content, (str, list)):
        return extract_text(content)
    return ""


def is_refusal(message: Any) -> bool:
    """True when the message/chunk carries stop_reason == "refusal"."""
    metadata = getattr(message, "response_metadata", None)
    if not isinstance(metadata, dict):
        return False
    return metadata.get("stop_reason") == "refusal"


def answer_text(message: Any) -> str:
    """Stripped answer text; raises LLMRefusalError on a refusal (even with
    partial text) and LLMEmptyResponseError when there is no text."""
    if is_refusal(message):
        raise LLMRefusalError("model refused")
    text = extract_text(message).strip()
    if not text:
        raise LLMEmptyResponseError("model returned no text")
    return text


def parse_structured(message: Any, schema: Type[_T]) -> _T:
    """answer_text, then Pydantic validation of the JSON against `schema`."""
    return schema.model_validate_json(answer_text(message))


class StreamTextCollector:
    """Accumulates streamed text and notices a refusal.

    feed(chunk) returns the chunk's text ("" for thinking-only or metadata
    chunks); .text is everything so far; .refused becomes True when a chunk
    (the final message_delta) carries stop_reason "refusal".
    """

    def __init__(self) -> None:
        self.text: str = ""
        self.refused: bool = False

    def feed(self, chunk: Any) -> str:
        if is_refusal(chunk):
            self.refused = True
        piece = extract_text(chunk)
        if piece:
            self.text += piece
        return piece
