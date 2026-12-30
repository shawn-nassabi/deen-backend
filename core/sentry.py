import asyncio
import logging
import os

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from core.config import SENTRY_DSN

# D-05: Both SENTRY_ENABLED=true AND SENTRY_DSN must be set for Sentry to activate.
# Absence of either leaves Sentry completely silent — safe for local dev.
SENTRY_ENABLED: bool = os.getenv("SENTRY_ENABLED", "").lower() == "true"


def _drop_cancelled_error(event: dict, hint: dict) -> dict | None:
    """Drop Sentry events whose top-level exception is asyncio.CancelledError.

    A benign SSE client disconnect on a streaming endpoint surfaces as
    CancelledError in uvicorn's `BaseException` ASGI catch (h11_impl.py),
    which then becomes a Sentry event via LoggingIntegration (event_level=ERROR).
    Per-handler fixes in api/primers.py and core/pipeline_langgraph.py turn
    these into INFO logs, but this filter is the safety net for any code
    path that adds the same vulnerability later.

    Returning None tells the Sentry SDK to discard the event entirely.
    """
    exc_info = hint.get("exc_info") if hint else None
    if exc_info and exc_info[0] is asyncio.CancelledError:
        return None
    return event


def _scrub_pii(event: dict, hint: dict) -> dict:
    """Remove request body from Sentry error events.

    D-08: Drops event["request"]["data"] entirely — the most defensive
    approach for GDPR Article 9 special-category data (Islamic religious content).
    Stack traces and tags are preserved; only the request body is removed.

    Note (D-09): before_send applies to error/exception events only.
    Sentry Logs use a separate delivery path — Phases 14-16 control
    log PII by not including user_query in extra={} fields.
    """
    if "request" in event:
        event["request"].pop("data", None)
    return event


def _before_send(event: dict, hint: dict) -> dict | None:
    """Composed before_send: filter CancelledError first, then scrub PII."""
    event = _drop_cancelled_error(event, hint)
    if event is None:
        return None
    return _scrub_pii(event, hint)


if SENTRY_ENABLED and SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        send_default_pii=False,
        environment=os.getenv("ENV", "development"),
        integrations=[
            # FastApiIntegration and StarletteIntegration are auto-enabled by sentry-sdk[fastapi].
            # LoggingIntegration must be listed explicitly — it is NOT auto-enabled.
            LoggingIntegration(
                level=logging.INFO,           # breadcrumbs threshold
                event_level=logging.ERROR,    # error event threshold
                sentry_logs_level=logging.INFO,  # Sentry Logs threshold
            )
        ],
        before_send=_before_send,
        enable_logs=True,
    )


def bind_sentry_scope(
    cid: str,
    endpoint: str,
    session_id: str | None = None,
    user_id: str | None = None,
) -> None:
    """Set per-request Sentry tags on the current isolation scope.

    No-op when SENTRY_ENABLED is False. Route handlers in Phase 14+ call
    this after extracting session_id and user_id from the request context.

    D-07 CORRECTED: Uses get_isolation_scope().set_tag() — the non-deprecated API
    at sentry-sdk 2.27.0 that does not emit DeprecationWarning on every call.
    FastApiIntegration (auto-enabled) creates a fresh isolation_scope per request
    via SentryAsgiMiddleware, so set_tag() correctly targets the per-request scope.
    """
    if not SENTRY_ENABLED:
        return
    scope = sentry_sdk.get_isolation_scope()
    scope.set_tag("correlation_id", cid)
    scope.set_tag("endpoint", endpoint)
    if session_id:
        scope.set_tag("session_id", session_id)
    if user_id:
        scope.set_tag("user_id", user_id)


def record_cache_metrics_breadcrumb(
    *,
    cache_efficiency_ratio: float,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    iterations: int,
    input_tokens_total: int | None = None,
    output_tokens_total: int | None = None,
    usage_by_site: dict | None = None,
    effort_level: str | None = None,
) -> None:
    """Emit a per-turn cache-efficiency breadcrumb on the current Sentry scope.

    No-op when SENTRY_ENABLED is False (D-09) — local dev / unit tests must not
    require Sentry. Called once per /chat/stream/agentic (or /chat/agentic) turn
    at the SSE `done` boundary (D-01, D-02). Caller pre-computes the ratio and
    handles the cold-cache (denominator 0) case as 0.0 (D-06).

    Note: correlation_id is auto-attached via the request's isolation scope
    (set by bind_sentry_scope in api/chat.py); the data dict carries diagnostic
    counts only.

    Args:
        cache_efficiency_ratio: cache_read / (cache_read + cache_creation), 0.0..1.0
        cache_read_tokens: sum across all _agent_node iterations this turn
        cache_creation_tokens: sum across all _agent_node iterations this turn
        iterations: number of _agent_node calls this turn
        input_tokens_total: per-turn raw (uncached) input tokens across all
            instrumented call sites (token-cost Phase 0); omitted when the
            request accumulator recorded nothing (e.g. stub-driven tests)
        output_tokens_total: per-turn output tokens across all sites; same
            omission rule as input_tokens_total
        usage_by_site: per-site usage map from core.token_telemetry; same
            omission rule
        effort_level: requested DEE-61 effort level; the caller passes it
            only when it is not the default ("high")
    """
    if not SENTRY_ENABLED:
        return
    data = {
        "cache_efficiency_ratio": cache_efficiency_ratio,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "iterations": iterations,
    }
    # Additive token-usage fields (token-cost Phase 0): only attached when the
    # accumulator saw real usage, so the D-08 four-key shape is preserved for
    # stub-driven runs (tests/test_cache_metrics_breadcrumb.py).
    if input_tokens_total is not None:
        data["input_tokens_total"] = input_tokens_total
    if output_tokens_total is not None:
        data["output_tokens_total"] = output_tokens_total
    if usage_by_site is not None:
        data["usage_by_site"] = usage_by_site
    if effort_level is not None:
        data["effort_level"] = effort_level
    sentry_sdk.add_breadcrumb(
        category="cache_metrics",
        level="info",
        message="cache_efficiency",
        data=data,
    )
