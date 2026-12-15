# Quick Task 261125-ocd: Migrate LARGE_LLM to claude-sonnet-5-5 - Context

**Branch:** `feat/sonnet-5-5-migration`, cut from `release` (b36dc8b). Stay on it. Never rebase onto or merge `main`.
Labels: [USER] = the user's decision. [ORCH] = orchestrator's choice. [VERIFIED] = checked offline or read in code. [GUIDE] = from Anthropic's migration guide, not tested live.

## Ground rules

- [USER] Work only on this branch; migrate to Sonnet 5.5; keep thinking/effort similar to today.
- `CLAUDE.md` has the user's own uncommitted edits. Do not edit, stage, revert or reformat it. Report any doc lines in it that go stale.
- [USER] The Linear ticket is DEE-72. The executor makes local, atomic commits on this branch, each subject prefixed `DEE-72: ` (e.g. `DEE-72: feat: ...`) and each message ending with the line `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Stage files by explicit path only (never `git add -A`, `.` or `commit -a`) so `CLAUDE.md` is never included. The planner does not commit. Nobody pushes, opens PRs, or changes anything in Linear.
- Do not edit `.env` (secrets). `.env.example` is in scope. Do not print secret values.
- No live API calls (Anthropic, Pinecone, Supabase): they cost money and need the user's OK. Verify offline.
- [USER] `SMALL_LLM` also migrates: `claude-haiku-4-5-20251001` -> `claude-haiku-5-5`. See the Haiku addendum at the end; it supersedes anything above that says Haiku is out of scope. Leave `scripts/translate_references.py` and `scripts/translate_references_claude_cli.py` alone (own pinned models).
- Honour the DEE-60 invariants in CLAUDE.md (cached prefix byte stability, append-only agent loop, etc).

## Current behaviour (parity target)

- [VERIFIED] No `thinking`, `effort` or `output_config` is set anywhere in app code. On Sonnet 4.6 that means thinking OFF and effort at the API default, `high`.
- [ORCH] Parity on 5.5: `thinking={"type": "between_tools"}` plus explicit `output_config={"effort": "high"}`. Effort levels are recalibrated on 5.5 [GUIDE], so "high" is the same name, not the same amount of work; make it one constant/env setting so it can be tuned.

## Sonnet 5.5 API facts [GUIDE]

- Model ID is exactly `claude-sonnet-5-5`, no date suffix.
- `{"type": "disabled"}` and `budget_tokens` are 400s. `between_tools` is the thinking-off setting: effort `high` or below only, no other field inside `thinking`, no beta header.
- `between_tools` is accepted ONLY by Sonnet 5.5; any other model 400s on it. `output_config.effort` errors on Haiku 4.5 / Sonnet 4.5.
- Non-default `temperature` / `top_p` / `top_k` are 400s.
- Forced `tool_choice` (`any` / `tool`) is a 400. Use `output_config.format` (JSON schema) for structured data.
- With tools, notes between tool calls can come back as `thinking` blocks; pass them back unchanged. Earlier history must not be edited.
- About 30% more tokens for the same text than 4.6. Min cacheable prefix 512 tokens (4.6: 1024).
- Can return HTTP 200 with `stop_reason: "refusal"` and little or no content.
- Prices per MTok: $2 in, $10 out, $0.10 cache read (0.05x), $2.50 5-min cache write (1.25x).

## Findings in this repo

- [VERIFIED] Pinned: anthropic 0.92.0, langchain-anthropic 0.3.22, langchain-core 0.3.84. The SDK's `MessageCreateParams` has `output_config`. `ChatAnthropic(thinking=..., model_kwargs={"output_config": ...})` puts both in the payload. Upgrading these packages is not wanted unless unavoidable.
- [VERIFIED] `with_structured_output` in this version forces `tool_choice={"type": "tool"}` -> 400. Used in `modules/fiqh/classifier.py` and `modules/fiqh/sea.py` (sync and async). Not verified: whether the pinned stack accepts `output_config.format`; confirm the payload shape offline. Structured output needs `additionalProperties: false`, and effort and format share `output_config`, so one must not clobber the other.
- [VERIFIED] Temperature is sent by the agent (`agents/core/chat_agent.py:100`, default 0.7 in `agents/config/agent_config.py`, client-overridable, as is `agent_model`) and the translator (`core/chat_models.py`, `.bind(temperature=0)`).
- [VERIFIED] A response with a thinking block plus text makes `AIMessage.content` a list, so `.strip()` raises AttributeError. With `between_tools` and no tools the content should be one text block, but parsing must not rely on that.
- Text-reading sites: `modules/classification/classifier.py`, `modules/translation/translator.py`, `modules/enhancement/enhancer.py`, `modules/fiqh/{refiner,generator,decomposer,filter}.py`, `modules/generation/{generator,stream_generator}.py`, `agents/core/chat_agent.py` (415-620), `agents/core/{universal_memory_agent,memory_consolidator}.py`, `services/summary_service.py`, `services/primer_service.py`, `core/pipeline_langgraph.py` streaming (~489, ~569). Re-grep; this list may be incomplete. History readers of stored messages do not need changing.
- [VERIFIED] `max_tokens`: generator 4096 (a benchmark answer reached 4,090), classifier 2048, SEA 4096, translator 1024, enhancer 512 (Haiku), agent default 4096. There is a 60s timeout on every model.
- [VERIFIED] Fiqh classifier errors return `OUT_OF_SCOPE_FIQH`, and `_route_after_fiqh_check` sends that to the general agent, so a failing classifier silently bypasses FAIR-RAG and the UNETHICAL gate. The except block in `_fiqh_classification_node` (category `""`) has the same effect. `scripts/token_bench.py` hardcodes Sonnet $3/$15 and 0.1x cache reads, and its judge follows `LARGE_LLM`.

## Required outcome

1. `LARGE_LLM` default becomes `claude-sonnet-5-5` in `core/config.py`, `.env.example`, `agents/config/agent_config.py`, and the `api/chat.py:158` example.
2. One central place decides per-model request settings. [ORCH] Rolling back with `LARGE_LLM=claude-sonnet-4-6`, or a client `agent_model` override, must still work: `between_tools`, effort and temperature are sent only to models that accept them.
3. No forced tool choice. Classifier and SEA use JSON-schema structured output, keep their Pydantic validation and their token telemetry.
4. One shared helper extracts text from a string or block-list content, used at every text-reading site including streaming.
5. [ORCH] Fiqh classification failure fails closed: a distinct outcome that ends the turn with a short "can't check this right now, please try again" message, never the general agent. A genuine `OUT_OF_SCOPE_FIQH` answer still goes to the general agent.
6. Refusals (`stop_reason == "refusal"`) are handled before content is used, on streaming and non-streaming paths: never an empty answer, never a fabricated ruling, existing disclaimers kept, SSE event contract unchanged.
7. `max_tokens` raised where the new tokenizer could truncate (generator about 8000; judge the rest), keeping the 60s timeout in mind and reporting any concern.
8. `scripts/token_bench.py`: 5.5 prices and cache-read rate, old runs still priced as 4.6, judge model fixed independently of `LARGE_LLM`, judge call valid for its model. `scripts/hikmah_generation/generate_hikmah_tree.py`: its LARGE_LLM path must not break.
9. Tests updated, plus new ones that assert real request payloads (built offline) contain no forced tool_choice, no temperature for 5.5, the right thinking/effort; list-content parsing; fail-closed routing; refusal handling; 4.6 rollback payload.

## Test environment

Baseline on `release`, before any change: `venv/bin/python -m pytest tests -q` stops at 17 collection errors. At least some are `RuntimeError: Failed to import transformers...`; `core/config.py` also raises on missing `CHAT_RATE_LIMIT_*` env vars when imported directly. Causes not diagnosed. Run with `--continue-on-collection-errors` to get a comparable before/after result, and do not modify the venv. Report which tests could not be collected and so were not run.

## Addendum: Haiku 5.5 (added after planning started)

- [USER] Production is probably on Sonnet 4.6 and Haiku 4.5 (the user is not certain). Both move: `claude-sonnet-5-5` and `claude-haiku-5-5` (exact IDs, no date suffix).
- [VERIFIED] `SMALL_LLM` is used only through `get_enhancer_model()` (512 max_tokens): `modules/enhancement/enhancer.py`, `services/summary_service.py`, `services/primer_service.py` (module-level `primers_model`, also streams). Today it sends no thinking, effort or temperature. Re-grep to confirm.
- [GUIDE] Haiku 5.5 thinks by default, and thinking counts toward `max_tokens`, so the 512 cap could be used up before any text. Thinking off is `thinking={"type": "disabled"}`, allowed at effort `high` or below. `between_tools` is a 400 on Haiku 5.5; `disabled` is a 400 on Sonnet 5.5. The settings are not interchangeable.
- [GUIDE] Effort default on Haiku 5.5 is `medium`; `effort` errors on Haiku 4.5. Non-default temperature/top_p, any top_k, prefill and budget_tokens are 400s. Forced tool_choice is accepted (unlike Sonnet 5.5). About 30% more tokens. Min cacheable prefix 512 tokens (Haiku 4.5: 4096). Can return `stop_reason: "refusal"`; never send `fallbacks`.
- [GUIDE] Prices per MTok for prompts up to 100K tokens: $0.10 in, $0.50 out, cache read 0.1x, 5-min write 1.25x. Above 100K tokens: $0.50 / $2.50.
- [ORCH] Parity on Haiku 5.5: thinking `disabled` plus explicit effort `medium` (Haiku 4.5 has no effort setting to match).

Required outcome changes:
1. `SMALL_LLM` default becomes `claude-haiku-5-5` in `core/config.py` and `.env.example`.
2. The per-model settings cover four models: Sonnet 5.5, Haiku 5.5, Sonnet 4.6, Haiku 4.5. Each of LARGE_LLM and SMALL_LLM must roll back on its own, and either env var must work with any of the four. An unknown model gets no extra settings.
3. Raise the 512 cap if the new tokenizer could truncate enhancer, summary or primer output.
4. `scripts/token_bench.py`: Haiku 5.5 prices too, old runs still priced as Haiku 4.5.
5. `core/prompt_templates.py:204` says a prompt is not cached because Haiku needs a 4096-token prefix. With a 512 minimum that reasoning is stale: correct the comment, but do not add caching here (report whether it would now be worth it).
6. Tests cover the Haiku 5.5 and Haiku 4.5 payloads as well.
7. Moving classifier or fiqh calls from LARGE_LLM to Haiku is out of scope.
