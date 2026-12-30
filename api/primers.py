from fastapi import APIRouter, HTTPException, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
import anyio
import asyncio
import logging
import json
from typing import Annotated

from db.session import SessionLocal, get_db
from db.crud.lessons import lesson_crud
from services.primer_service import PrimerService
from services.primer_translation_service import get_localized_baseline_primer
from core.languages import DEFAULT_LANGUAGE, AppLanguage
from core.auth import auth
from core.authz import current_user_id, forbid_other_user
from core.context import correlation_id as correlation_id_ctx
from core.sentry import bind_sentry_scope
from models.JWTBearer import JWTAuthorizationCredentials
from models.schemas import (
    PersonalizedPrimerRequest,
    PersonalizedPrimerResponse,
    BaselinePrimerResponse
)

logger = logging.getLogger(__name__)

primers_router = APIRouter(
    prefix="/primers",
    tags=["primers"]
)


# Sync-DB rule for this router: the sync SQLAlchemy pool (db/session.py) is
# tiny (2+1) and blocking. Never run a sync DB call directly on the event loop
# from an ``async def`` handler -- a pool checkout that has to wait blocks the
# loop, and the sync routes holding the connections can't run their get_db
# teardown (it is scheduled through the loop), so every request on the worker
# deadlocks until pool_timeout (30 s). Use a plain ``def`` handler (FastAPI
# runs it in the threadpool) or ``await run_in_threadpool(...)``.


@primers_router.get("/{lesson_id}/baseline", response_model=BaselinePrimerResponse)
def get_baseline_primer(
    lesson_id: int,
    credentials: JWTAuthorizationCredentials = Depends(auth),
    db: Session = Depends(get_db),
    # Annotated form so AppLanguage's validator runs (a `= Query(...)` default
    # skips it): case-insensitive, unknown value -> 422.
    language: Annotated[
        AppLanguage,
        Query(
            description="App display language (english, arabic, farsi, urdu, german, "
            "'bahasa melayu', french; case-insensitive). Defaults to English. Other "
            "languages get a cached machine translation of the English primer, or the "
            "English primer if translation is unavailable.",
        ),
    ] = DEFAULT_LANGUAGE,
):
    """
    Get baseline primer for a lesson.
    Returns preset bullets and glossary that are shown to all users.
    """
    corr_id = correlation_id_ctx.get()
    bind_sentry_scope(corr_id, "/primers/{lesson_id}/baseline", user_id=None)

    try:
        logger.info(
            "Fetching baseline primer",
            extra={"correlation_id": corr_id, "lesson_id": lesson_id, "endpoint": "/primers/{lesson_id}/baseline"},
        )

        lesson = lesson_crud.get(db, lesson_id)
        if not lesson:
            logger.warning(
                "Lesson not found",
                extra={"correlation_id": corr_id, "lesson_id": lesson_id},
            )
            raise HTTPException(status_code=404, detail="Lesson not found")

        # Read everything off the row first: on a translation cache miss the
        # service closes the session (releasing the pooled connection) before
        # its LLM call.
        lesson_row_id = lesson.id
        updated_at = lesson.baseline_primer_updated_at
        baseline_bullets = lesson.baseline_primer_bullets or []
        glossary = lesson.baseline_primer_glossary or {}
        if language != DEFAULT_LANGUAGE:
            # Never raises: falls back to the English values on any failure.
            baseline_bullets, glossary = get_localized_baseline_primer(
                db,
                lesson_id=lesson_row_id,
                bullets=baseline_bullets,
                glossary=glossary,
                language=language,
            )

        logger.info(
            "Baseline primer fetched successfully",
            extra={"correlation_id": corr_id, "lesson_id": lesson_id, "language": language},
        )

        return BaselinePrimerResponse(
            lesson_id=lesson_row_id,
            baseline_bullets=baseline_bullets,
            glossary=glossary,
            updated_at=updated_at
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error fetching baseline primer",
            exc_info=True,
            extra={"correlation_id": corr_id, "lesson_id": lesson_id},
        )
        raise HTTPException(status_code=500, detail="Internal server error")


@primers_router.post("/personalized", response_model=PersonalizedPrimerResponse)
async def get_personalized_primer(
    request: PersonalizedPrimerRequest,
    caller_id: str = Depends(current_user_id),
    db: Session = Depends(get_db),
):
    """
    Get personalized "For You" primer section.

    Request body:
    - user_id: The caller's own user id; any other value is a 403
    - lesson_id: Lesson to generate primer for
    - force_refresh: Optional, bypass cache and regenerate
    - filter: Optional, if True use embeddings-based filtering, if False use all notes (default: False)
    - language: Optional app display language (default "english"); bullets are generated in it

    Returns:
    - personalized_bullets: List of 2-3 personalized prerequisite explanations
    - generated_at: Timestamp when primer was generated
    - from_cache: Whether result came from cache
    - stale: Whether cache was stale (returned anyway)
    - personalized_available: Whether personalization was possible
    """
    forbid_other_user(request.user_id, caller_id)
    corr_id = correlation_id_ctx.get()
    bind_sentry_scope(corr_id, "/primers/personalized", user_id=caller_id)

    try:
        logger.info(
            "Generating personalized primer",
            extra={
                "correlation_id": corr_id,
                "user_id": caller_id,
                "lesson_id": request.lesson_id,
                "force_refresh": request.force_refresh,
                "filter": request.filter,
                "language": request.language,
                "endpoint": "/primers/personalized",
            },
        )

        # Validate lesson exists
        lesson = await run_in_threadpool(lesson_crud.get, db, request.lesson_id)
        if not lesson:
            logger.warning(
                "Lesson not found",
                extra={"correlation_id": corr_id, "lesson_id": request.lesson_id},
            )
            raise HTTPException(status_code=404, detail="Lesson not found")

        service = PrimerService(db)
        result = await service.generate_personalized_primer(
            user_id=caller_id,
            lesson_id=request.lesson_id,
            force_refresh=request.force_refresh,
            filter=request.filter,
            language=request.language,
        )

        logger.info(
            "Personalized primer generated",
            extra={
                "correlation_id": corr_id,
                "user_id": caller_id,
                "lesson_id": request.lesson_id,
                "filter": request.filter,
                "from_cache": result.get("from_cache"),
                "personalized_available": result.get("personalized_available"),
            },
        )

        return PersonalizedPrimerResponse(**result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error generating personalized primer",
            exc_info=True,
            extra={
                "correlation_id": corr_id,
                "user_id": caller_id,
                "lesson_id": request.lesson_id,
                "filter": request.filter,
            },
        )

        # Return fallback response instead of 500 error
        return PersonalizedPrimerResponse(
            personalized_bullets=[],
            generated_at=None,
            from_cache=False,
            stale=False,
            personalized_available=False
        )


@primers_router.post("/personalized/stream")
async def stream_personalized_primer(
    request: PersonalizedPrimerRequest,
    caller_id: str = Depends(current_user_id),
):
    """
    Stream personalized primer generation in real-time.

    Request body:
    - user_id: The caller's own user id; any other value is a 403
    - lesson_id: Lesson to generate primer for
    - force_refresh: Optional, bypass cache and regenerate
    - filter: Optional, if True use embeddings-based filtering, if False use all notes (default: False)
    - language: Optional app display language (default "english"); bullets are generated in it

    This endpoint returns Server-Sent Events (SSE) with the following event types:
    - status: Status updates (checking cache, generating, etc.)
    - llm_chunk: Raw LLM tokens as they're generated (real-time streaming)
    - bullet: Individual parsed bullet after LLM completes
    - metadata: Final metadata (from_cache, personalized_available, etc.)
    - error: Error information
    - done: Completion signal

    Example SSE format:
    event: status
    data: {"message": "Checking cache..."}

    event: llm_chunk
    data: {"content": "{\n  \"person"}

    event: bullet
    data: {"index": 0, "content": "First personalized bullet..."}

    event: done
    data: {"success": true}
    """
    forbid_other_user(request.user_id, caller_id)
    corr_id = correlation_id_ctx.get()
    bind_sentry_scope(corr_id, "/primers/personalized/stream", user_id=caller_id)

    async def event_generator():
        """Generate SSE events for streaming primer generation"""
        # The stream owns its own session instead of using Depends(get_db):
        # in this FastAPI version yield-dependencies are torn down when the
        # handler returns the StreamingResponse, i.e. BEFORE this generator
        # runs, so a dependency session would be closed up front and then
        # silently re-checked-out (and never closed) by the queries below.
        # PrimerService runs every DB step in the threadpool and releases the
        # connection before the LLM stream; this finally returns it for good.
        db = SessionLocal()
        try:
            logger.info(
                "Starting streaming primer generation",
                extra={
                    "correlation_id": corr_id,
                    "user_id": caller_id,
                    "lesson_id": request.lesson_id,
                    "force_refresh": request.force_refresh,
                    "filter": request.filter,
                    "language": request.language,
                    "endpoint": "/primers/personalized/stream",
                },
            )

            # Send initial status
            yield f"event: status\ndata: {json.dumps({'message': 'Starting primer generation...'})}\n\n"

            # Validate lesson exists
            lesson = await run_in_threadpool(lesson_crud.get, db, request.lesson_id)
            if not lesson:
                logger.warning(
                    "Lesson not found",
                    extra={"correlation_id": corr_id, "lesson_id": request.lesson_id},
                )
                yield f"event: error\ndata: {json.dumps({'error': 'Lesson not found'})}\n\n"
                yield f"event: done\ndata: {json.dumps({'success': False})}\n\n"
                return

            service = PrimerService(db)

            # Stream the generation process
            async for event in service.stream_personalized_primer(
                user_id=caller_id,
                lesson_id=request.lesson_id,
                force_refresh=request.force_refresh,
                filter=request.filter,
                language=request.language,
            ):
                event_type = event.get("type", "status")
                event_data = {k: v for k, v in event.items() if k != "type"}

                # Format as SSE
                yield f"event: {event_type}\ndata: {json.dumps(event_data)}\n\n"

            # Send completion event
            yield f"event: done\ndata: {json.dumps({'success': True})}\n\n"

            logger.info(
                "Streaming primer generation completed",
                extra={
                    "correlation_id": corr_id,
                    "user_id": caller_id,
                    "lesson_id": request.lesson_id,
                    "filter": request.filter,
                },
            )

        except asyncio.CancelledError:
            # Client closed the SSE connection mid-stream (frontend nav, tab close,
            # network drop). This is a normal end-of-stream condition, not an
            # application error. Logged at INFO so LoggingIntegration does not
            # capture it as a Sentry event. Re-raise so anyio's cancel scope can
            # unwind cleanly — swallowing CancelledError in an async generator
            # corrupts the surrounding cancel scope.
            logger.info(
                "Client disconnected during primer stream",
                extra={
                    "correlation_id": corr_id,
                    "user_id": caller_id,
                    "lesson_id": request.lesson_id,
                    "endpoint": "/primers/personalized/stream",
                },
            )
            raise

        except HTTPException as http_exc:
            logger.error(
                "HTTP error in streaming primer generation",
                exc_info=True,
                extra={"correlation_id": corr_id, "endpoint": "/primers/personalized/stream"},
            )
            yield f"event: error\ndata: {json.dumps({'error': str(http_exc.detail)})}\n\n"
            yield f"event: done\ndata: {json.dumps({'success': False})}\n\n"

        except Exception as e:
            logger.error(
                "Error in streaming primer generation",
                exc_info=True,
                extra={
                    "correlation_id": corr_id,
                    "user_id": caller_id,
                    "lesson_id": request.lesson_id,
                    "filter": request.filter,
                },
            )

            # Send error event
            yield f"event: error\ndata: {json.dumps({'error': 'Internal server error', 'personalized_available': False})}\n\n"
            yield f"event: done\ndata: {json.dumps({'success': False})}\n\n"

        finally:
            # Shielded so the connection is still returned when the client
            # disconnects (the generator is being cancelled at this point).
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(db.close)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Disable buffering in nginx
        }
    )
