---
phase: 261214-sqx
plan: 01
type: quick
autonomous: true
files_modified:
  - tests/test_agentic_streaming_pipeline.py
  - tests/test_primer_service.py
---

# Quick Task 261214-sqx: Fix outdated test mocks (streaming pipeline + primer service)

## Goal

Bring 9 failing unit tests back in line with production code that changed under them.
Test-only change: no production code is modified.

## Root causes (diagnosed before planning)

| Test | Drift |
|---|---|
| `test_agentic_streaming_pipeline.py` × 3 streaming tests | Patch sync `core.memory.make_history` / `chat_persistence_service.append_turn_to_runtime_history`; the pipeline now awaits `amake_history(...).aget_messages()` / `aappend_turn_to_runtime_history` (DEE-43). |
| `test_retrieve_quran_tafsir_tool_returns_error_payload` | Calls the now-async tool via sync `.invoke()` and patches sync `retrieve_quran_documents`; the tool awaits `aretrieve_quran_documents` (DEE-41/42). |
| `test_primer_service.py` × 2 generation-flow tests | Patch `services.primer_service.lesson_crud` (imported locally inside the methods) and `small_llm` (renamed to `primers_model`). |
| `test_fetch_signals_with_embeddings` | Embedding path now requires `filter=True` (commit 2ff1782). |
| `test_assess_similarity_quality_high` / `_medium` | Score is now `min(avg_similarity, SIGNAL_QUALITY_THRESHOLD)`; the note/interaction bonuses were removed deliberately (commit 6d0f832). |

## Tasks

1. Streaming pipeline: async fakes for history + persistence; `ainvoke` + async retriever patch for the Quran tool test. Keep all original assertions.
2. Primer: patch `db.crud.lessons.lesson_crud` and `primers_model`; pass `filter=True` where the tested path needs it; assert the current capped-similarity contract relative to `SIGNAL_QUALITY_THRESHOLD`; strengthen the force-refresh test to assert the LLM was awaited and the cache was not read.

## Verification

- `pytest tests/test_agentic_streaming_pipeline.py tests/test_primer_service.py -q` all green.
- Full `pytest tests -q`: only the pre-existing wall-clock concurrency gates may still fail.
