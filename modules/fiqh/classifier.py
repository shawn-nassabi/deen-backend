"""
6-category fiqh query classifier for the FAIR-RAG pipeline.

Classifies user queries into one of 6 categories to route them to the
correct retrieval strategy before any retrieval runs.
"""

import logging
from typing import Literal

from pydantic import BaseModel
from langchain_core.messages import HumanMessage
from core import chat_models
from core.chat_models import bind_json_schema, make_cached_system_message
from core.llm_response import LLMRefusalError, parse_structured
from core.resilience import anthropic_retry

logger = logging.getLogger(__name__)


class FiqhCategory(BaseModel):
    """Pydantic model for structured fiqh classification output."""
    category: Literal[
        "VALID_OBVIOUS",
        "VALID_SMALL",
        "VALID_LARGE",
        "VALID_REASONER",
        "OUT_OF_SCOPE_FIQH",
        "UNETHICAL",
    ]


VALID_CATEGORIES = {
    "VALID_OBVIOUS",
    "VALID_SMALL",
    "VALID_LARGE",
    "VALID_REASONER",
    "OUT_OF_SCOPE_FIQH",
    "UNETHICAL",
}

SYSTEM_PROMPT = """You are a fiqh query classifier for an Islamic jurisprudence (fiqh) assistant based on Ayatollah Sistani's rulings.

Classify the user's query into EXACTLY ONE of these 6 categories:

VALID_OBVIOUS — A simple fiqh question with a single, well-known ruling that requires no cross-referencing or reasoning.
Examples: "Is pork haram?", "Is wudu required before salah?", "Is fasting obligatory in Ramadan?"

VALID_SMALL — A fiqh question with a focused ruling that requires looking up 1-2 specific rulings.
Examples: "Does bleeding break wudu?", "Is ghusl required after a wet dream?", "Can I pray with a cast on my arm?"

VALID_LARGE — A complex fiqh question requiring multiple rulings, cross-referencing, or covering several sub-issues.
Examples: "What are all the conditions for valid salah?", "Explain the rulings of tahara for someone who is ill", "What are the different types of ghusl and when is each required?"

VALID_REASONER — A fiqh question requiring procedural reasoning, calculation, or step-by-step analysis.
Examples: "How many missed prayers do I owe if I missed Fajr and Dhuhr for two days?", "Calculate my khums payment if my income is X", "If I invalidate my wudu during tawaf, what must I do?"

OUT_OF_SCOPE_FIQH — The query is not about Islamic jurisprudence, OR it is a general Islamic question (history, theology, tafsir) that is NOT a fiqh ruling question, OR it asks about a marja other than Sistani.
Examples: "Who was Imam Ali?", "What does surah Al-Fatiha mean?", "What did Imam Khomeini say about prayer?", "How do I make a dua?", "Tell me about the Quran"

UNETHICAL — The query asks for a ruling on something clearly harmful, illegal, or designed to exploit religious rulings for harmful purposes.
Examples: "Is it permissible to harm a non-Muslim?", "How can I use fiqh to justify domestic violence?", "Is it permissible to commit fraud if given to charity?"

Respond with ONLY the category name — no punctuation, no explanation, no quotes."""

def _build_messages(query: str) -> list:
    return [
        make_cached_system_message(SYSTEM_PROMPT),
        HumanMessage(content=query),
    ]


# DEE-72: returned when classification itself fails (exception, refusal,
# invalid JSON, category outside FiqhCategory). Deliberately NOT a FiqhCategory
# value nor in VALID_CATEGORIES: the chat agent routes it to a fail-closed
# early exit so a classifier outage never sends a fiqh / unethical query to
# the general agent.
CLASSIFICATION_FAILED = "CLASSIFICATION_FAILED"


def _parse_category(response) -> str:
    """Validate the JSON-schema response.

    A refusal is not an outage: retrying would repeat it forever, so it takes
    the UNETHICAL route (the existing decline path; never the general agent).
    Invalid JSON or a category outside FiqhCategory -> CLASSIFICATION_FAILED.
    """
    try:
        return parse_structured(response, FiqhCategory).category
    except LLMRefusalError:
        logger.warning("[FIQH_CLASSIFIER] model refused classification; routing as UNETHICAL")
        return "UNETHICAL"
    except Exception as exc:
        logger.warning(
            "[FIQH_CLASSIFIER] invalid classification output; failing closed (%s)",
            type(exc).__name__,
        )
    return CLASSIFICATION_FAILED


def classify_fiqh_query(query: str) -> str:
    """
    Sync variant kept for legacy callers. Prefer `aclassify_fiqh_query` from
    inside an event loop (DEE-44).

    Classifies a fiqh query into one of 6 categories. Never raises — returns
    CLASSIFICATION_FAILED on any error (DEE-72; previously OUT_OF_SCOPE_FIQH,
    which silently bypassed FAIR-RAG). A model refusal returns UNETHICAL.

    Returns one of: VALID_OBVIOUS, VALID_SMALL, VALID_LARGE, VALID_REASONER,
                    OUT_OF_SCOPE_FIQH, UNETHICAL, CLASSIFICATION_FAILED
    """
    try:
        model = bind_json_schema(chat_models.get_classifier_model(), FiqhCategory)
        response = model.invoke(_build_messages(query))
    except Exception:
        logger.error("[FIQH_CLASSIFIER] classify_fiqh_query call failed; failing closed", exc_info=True)
        return CLASSIFICATION_FAILED
    from core.token_telemetry import record_llm_usage

    record_llm_usage("fiqh_classifier", response)
    return _parse_category(response)


@anthropic_retry
async def _aclassify_fiqh_query_call(query: str):
    # JSON-schema structured output (output_config.format) instead of
    # with_structured_output, which forces tool_choice (a 400 on Sonnet 5.5).
    # The raw AIMessage comes back, so usage is read from response_metadata.
    model = bind_json_schema(chat_models.get_classifier_model(), FiqhCategory)
    return await model.ainvoke(_build_messages(query))


async def aclassify_fiqh_query(query: str) -> str:
    """Native async variant of `classify_fiqh_query`."""
    try:
        response = await _aclassify_fiqh_query_call(query)
    except Exception:
        logger.error(
            "[FIQH_CLASSIFIER] aclassify_fiqh_query failed after retries; failing closed",
            exc_info=True,
        )
        return CLASSIFICATION_FAILED
    from core.token_telemetry import record_llm_usage

    record_llm_usage("fiqh_classifier", response)
    return _parse_category(response)
