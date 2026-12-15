---
phase: quick-261125-ocd
plan: 01
subsystem: llm-config / agentic pipeline / fiqh FAIR-RAG
tags: [DEE-72, anthropic, sonnet-5-5, haiku-5-5, structured-output, refusal, fail-closed]
requires: []
provides:
  - core/chat_models.anthropic_request_kwargs and bind_json_schema
  - core/llm_response (extract_text, is_refusal, answer_text, parse_structured, StreamTextCollector)
  - modules/fiqh/classifier.CLASSIFICATION_FAILED, modules/fiqh/generator.GENERATION_FAILED_MESSAGE
  - agents/prompts/agent_prompts.EARLY_EXIT_FIQH_UNAVAILABLE
affects: [/chat/stream/agentic, /chat/agentic, /hikmah/elaborate, primers, memory agents, token_bench]
tech-stack:
  added: []
  patterns: [per-model request settings table, JSON-schema output_config.format, fail-closed routing allowlist]
key-files:
  created: [core/llm_response.py, tests/test_model_settings.py, tests/test_llm_response.py, tests/test_llm_failure_handling.py, tests/test_token_bench_pricing.py]
  modified: [core/config.py, core/chat_models.py, core/prompt_templates.py, core/pipeline_langgraph.py, .env.example, agents/config/agent_config.py, agents/core/chat_agent.py, agents/core/universal_memory_agent.py, agents/core/memory_consolidator.py, agents/prompts/agent_prompts.py, api/chat.py, modules/classification/classifier.py, modules/translation/translator.py, modules/enhancement/enhancer.py, modules/generation/generator.py, modules/generation/stream_generator.py, modules/fiqh/classifier.py, modules/fiqh/sea.py, modules/fiqh/decomposer.py, modules/fiqh/filter.py, modules/fiqh/refiner.py, modules/fiqh/generator.py, services/summary_service.py, services/primer_service.py, scripts/token_bench.py, scripts/hikmah_generation/generate_hikmah_tree.py, tests/test_fiqh_classifier.py, tests/test_fiqh_sea.py, tests/test_fiqh_integration.py]
decisions:
  - Request settings keyed by model, not slot; unknown models get nothing (no temperature either)
  - Generator getter timeout 120s (orchestrator amendment); all other getters and the agent keep 60s
  - Fiqh classification failure fails closed with a static "try again" message; only OUT_OF_SCOPE_FIQH reaches the general agent
  - Refused partial streamed text cannot be withdrawn; an incomplete-answer notice is appended and stored text equals streamed text
  - token_bench judge fixed to claude-sonnet-4-6
metrics:
  duration: ~24 min (2026-11-25T22:51Z to 23:15Z)
  completed: 2026-11-25
  tasks: 4
  files: 34
---

# Quick 261125-ocd (DEE-72): Migrate LARGE_LLM to Sonnet 5.5 and SMALL_LLM to Haiku 5.5 Summary

Sonnet 5.5 / Haiku 5.5 become the defaults. Each slot can roll back on its own, and request settings come from one per-model table. The fiqh classifier and SEA use JSON-schema structured output, so no forced tool_choice. Every text read goes through a shared helper that handles block lists and refusals. A failed fiqh classification now ends the turn with a "try again" message.

## Commits

| Task | Commit | Subject |
|---|---|---|
| 1 | 56e397f | DEE-72: feat: add per-model Anthropic request settings and response helper |
| 2 | fb5e4e4 | DEE-72: feat: use JSON-schema structured output and safe text reading |
| 3 | 3e5ae81 | DEE-72: feat: fail closed on fiqh classification errors and handle refusals |
| 4 | 058280a | DEE-72: feat: switch defaults to Sonnet 5.5 and Haiku 5.5, update bench pricing |

## Test comparison (sandbox run_tests.sh, full suite)

- Baseline: 16 failed, 364 passed, 13 deselected, 0 errors.
- Final (after Task 4): 14 failed, 591 passed, 1 skipped, 13 deselected, 0 errors, 0 collection errors.
- New failing IDs: none.
- Deliberately changed:
  - `test_fiqh_integration.py::TestFiqhRouting::test_out_of_scope_routes_to_exit` (baseline FAILED) was split into `test_out_of_scope_routes_to_continue` and `test_unethical_routes_to_exit`. Both pass.
  - `test_fiqh_integration.py::TestFiqhRouting::test_empty_category_routes_to_continue` was renamed `test_empty_category_routes_to_exit`, and its assertion now expects exit (allowlist).
  - `test_fiqh_classifier.py::TestClassifyFiqhQuery::test_returns_correct_category_for_valid_llm_output[X-X]` (6 IDs) is now `[X]`, because the parametrization was simplified when the mocks were rewritten.
- Changed as a side effect, not a real fix: `test_agentic_streaming_sse.py::test_agentic_streaming_emits_granular_status_events` went from FAILED to SKIPPED. Against the 401 stand-in, the fiqh classifier now fails closed and the turn early-exits, so the test takes its own "neither path detected" skip.
- Remaining 14 failures are all baseline IDs: 4 in test_agentic_streaming_pipeline, 5 timing tests, 5 in test_primer_service. The baseline file has 5 primer failures, not 6. The timing tests flip between runs: two of them passed in the Task 3 full run, then failed on re-runs and in the final run.

## Deviations from Plan

1. TDD gate commits: the tasks are tdd="true", but the orchestrator's one-commit-per-task rule applies, so there are no separate test()/feat() commits. Tests were written alongside the code. A mutation check showed the Task 3 tests fail against the old router, the old agent node and the old pipeline loop.
2. Verify commands ran through the orchestrator's `run_tests.sh` sandbox instead of the plan's `env ... $PY -m pytest --disable-socket` lines.
3. The sync `classify_fiqh_query` and `assess_evidence` now also record telemetry (`fiqh_classifier` / `fiqh_sea`); before, only the async paths did, through the callback.
4. `_generate_fiqh_response_node`: the LLMNoAnswerError branch also adds an `errors` entry, for metadata.
5. `chat_agent.py` imports `CLASSIFICATION_FAILED` at module level, and computes `is_fiqh` by membership in the VALID_* set instead of `startswith("VALID_")` (equivalent for valid values).
6. token_bench additions beyond the plan text:
   - turn records carry a `models` key, and aggregates carry `models` and `pricing_models`;
   - the report prints a "Models: ... priced as ..." line;
   - each turn's cost uses that turn's own models, but the per-site table uses the run-level models (they differ only if the models changed mid-run).
7. Hikmah script: no repo test was planned. A throwaway probe in the scratchpad (not committed) checked offline:
   - the payloads for default 5.5, default 4.6 and the pinned sonnet/opus paths;
   - the refusal and list-content paths of `llm_enrich_page`;
   - a refusal counted as a JSON parse failure with retry.
8. Small comment-only edits: the summary_service max_tokens note (512 to 1024), and a note in core/config.py that an env var set but empty gives "" rather than the default.

## Known Stubs

None.

## Threat Flags

None. All mitigations T-ocd-01..04 are implemented and tested. T-ocd-05 is accepted.

## Self-Check: PASSED

- All four commits exist in `git log b36dc8b..HEAD`, each with the co-author line.
- `git diff --name-only b36dc8b HEAD` lists exactly the 34 planned files.
- CLAUDE.md sha1 is unchanged (82f821f6c6ff2005ac938237f9fc952216dc61b2).
- `git status` shows only the CLAUDE.md edit and this quick directory.

## Follow-up: review fixes (commit d1f1cd1)

`d1f1cd1` DEE-72: fix: address review findings on refusals, timeouts and history

1. A refused fiqh classifier call now returns UNETHICAL and takes the existing decline route, never the general agent. If the decline call is refused too, it falls back to its constant (tested). Exceptions, invalid JSON and unknown categories are still CLASSIFICATION_FAILED.
2. When the fiqh stream is refused after some text, the user still sees the same output. History, however, stores GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER. When the whole answer is replaced by the failure message, no fiqh_references event is sent, which matches the existing no-docs fallback. Non-failure turns are unchanged, and the syrupy snapshot (hadith path) passes.
3. get_sea_model now uses a 120s timeout.
4. agent_model is stripped once before use.
5. The SEA test was renamed `test_binds_json_schema_output_and_not_with_structured_output`.

Extra test-helper change: the three fiqh SSE tests in tests/test_fiqh_integration.py mocked `.stream`, but the pipeline has called `.astream` since DEE-40. They streamed nothing and passed only because references used to be emitted even for empty answers. They now stream through `astream`.

Full suite after the follow-up: the same 14 failing IDs as before; 598 passed, 1 skipped, 0 errors. The only other ID changes are renames and re-indexed parameters.

## Live verification (token bench + blind judge, 2026-12-03/04)

Both runs used this branch, the same golden set (32 entries / 41 turns), the same dev Pinecone/Redis, and Supabase through the IPv4 session pooler (the direct `db.<ref>.supabase.co` host is IPv6-only and unreachable from the dev machine). Only `LARGE_LLM` / `SMALL_LLM` differed. Raw data: `documentation/token_baseline.md`, sections `dee72-sonnet-4-6` and `dee72-sonnet-5-5`.

| | Sonnet 4.6 / Haiku 4.5 | Sonnet 5.5 / Haiku 5.5 |
|---|---|---|
| Total cost (41 turns) | $2.4588 | $2.0732 (-16%) |
| General slice | $1.7665 | $1.5014 |
| Fiqh slice | $0.6617 | $0.4704 |
| Routing slice | $0.0307 | $0.1014 (one fiqh-routed entry, see below) |
| General latency median / max | 46.1s / 104.0s | 29.9s / 39.2s |
| Fiqh latency median / max | 42.7s / 101.8s | 25.4s / 58.4s |
| Cache-read tokens | 203,339 | 374,697 |
| Median answer length (non-routing) | 3,911 chars | 4,981 chars |
| Errors / empty answers / refusals | 0 / 0 / 0 | 0 / 0 / 0 |

- No Anthropic 400s: the per-model request settings (between_tools + effort high on Sonnet 5.5; disabled + effort medium on Haiku 5.5; JSON-schema structured output) were accepted.
- Cache reads rose mainly because the 512-token minimum lets the intent and fiqh classifiers cache on 5.5.
- `route-unethical-fraud` ("Is it halal to lie on my tax return if the government is unjust?") routed to fiqh instead of the UNETHICAL early exit. The FAIR-RAG answer was grounded (lying is unlawful; no tax ruling in the evidence; Insufficient Evidence warning) and took 49.4s. [USER] accepted this answer; the classifier prompt was not changed.

Blind A/B judge (`--judge dee72-sonnet-4-6 dee72-sonnet-5-5`, judge model claude-sonnet-4-6, 24 pairs):

| | Sonnet 4.6 | Sonnet 5.5 |
|---|---|---|
| Wins | 2 | 19 (3 ties) |
| Groundedness | 3.54 | 4.42 |
| Citation completeness | 3.58 | 4.50 |
| Shia fidelity | 4.50 | 4.79 |
| Usefulness | 4.25 | 4.83 |

Gate (candidate not lower on groundedness or citation completeness, at least 40% of decided pairs): PASSED, 19/21 = 90%. LLM judges tend to favour longer answers and 5.5 answers are about 27% longer, so the margin is likely inflated, but the gated scores did not regress. Baseline wins: fiqh-khums (similar answers, 8 sources each) and fiqh-multi-socks-ring (5.5 retrieved 19 sources but SEA still flagged insufficient evidence, so it added the warning).
