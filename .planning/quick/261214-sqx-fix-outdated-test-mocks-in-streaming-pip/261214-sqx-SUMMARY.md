---
phase: 261214-sqx
plan: 01
subsystem: tests
status: complete
tags: [tests, mocks, async, primers]
key-files:
  created: []
  modified:
    - tests/test_agentic_streaming_pipeline.py
    - tests/test_primer_service.py
commit: f415dc1
---

# Quick Task 261214-sqx Summary: Fix outdated test mocks

Test-only change; no production code touched. 9 previously failing tests now pass.

## Streaming pipeline (`tests/test_agentic_streaming_pipeline.py`, 4 fixed)

- Added `_async_recorder()` helper; all runtime-history persistence fakes now patch the
  async `aappend_turn_to_runtime_history`.
- History fake now patches `core.memory.amake_history` and exposes `async aget_messages()`.
  `prepend_summary_if_truncated` is a no-op for a one-message history, so it needs no mock.
- Quran tafsir tool test now runs `ainvoke()` and patches the async
  `aretrieve_quran_documents`.
- All original assertions unchanged.

## Primer service (`tests/test_primer_service.py`, 5 fixed)

- `lesson_crud` patched at `db.crud.lessons.lesson_crud` (the service imports it inside
  its methods); `small_llm` replaced by `primers_model` plus a `_fetch_lesson_content` stub.
- `filter=True` passed where the embeddings path and quality gate are under test.
- Similarity-quality tests now assert the current deliberate contract (commit 6d0f832):
  score = `min(avg_similarity, SIGNAL_QUALITY_THRESHOLD)`; written relative to the
  threshold so an env override doesn't break them.
- Force-refresh test strengthened: asserts the LLM was awaited once, the cache was not
  read, and the returned bullets.

## Verification

- `tests/test_agentic_streaming_pipeline.py`: 7/7 pass. `tests/test_primer_service.py`: 31/31 pass.
- Full suite: 648 passed, 3 failed. The 3 are wall-clock concurrency gates
  (`test_max_gap_between_sse_events_within_one_stream`, `test_concurrent_ainvoke_does_not_serialise`,
  `test_concurrency_threshold`); they also failed before this change, and two sibling timing
  tests passed on this run, so they are timing-sensitive on this machine rather than broken.

## Noted, not changed

`_assess_similarity_quality` still contains commented-out bonus code and debug `print()` calls.
