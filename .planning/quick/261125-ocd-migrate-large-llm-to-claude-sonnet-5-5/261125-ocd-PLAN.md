---
phase: quick-261125-ocd
plan: 01
type: execute
wave: 1
depends_on: []
files_modified:
  - core/config.py
  - core/chat_models.py
  - core/llm_response.py
  - core/prompt_templates.py
  - core/pipeline_langgraph.py
  - .env.example
  - agents/config/agent_config.py
  - agents/core/chat_agent.py
  - agents/core/universal_memory_agent.py
  - agents/core/memory_consolidator.py
  - agents/prompts/agent_prompts.py
  - api/chat.py
  - modules/classification/classifier.py
  - modules/translation/translator.py
  - modules/enhancement/enhancer.py
  - modules/generation/generator.py
  - modules/generation/stream_generator.py
  - modules/fiqh/classifier.py
  - modules/fiqh/sea.py
  - modules/fiqh/decomposer.py
  - modules/fiqh/filter.py
  - modules/fiqh/refiner.py
  - modules/fiqh/generator.py
  - services/summary_service.py
  - services/primer_service.py
  - scripts/token_bench.py
  - scripts/hikmah_generation/generate_hikmah_tree.py
  - tests/test_model_settings.py
  - tests/test_llm_response.py
  - tests/test_llm_failure_handling.py
  - tests/test_token_bench_pricing.py
  - tests/test_fiqh_classifier.py
  - tests/test_fiqh_sea.py
  - tests/test_fiqh_integration.py
autonomous: true
requirements: [QUICK-261125-ocd]

must_haves:
  truths:
    - "With no env override, large calls go to claude-sonnet-5-5 (thinking between_tools, effort high, no temperature) and small calls to claude-haiku-5-5 (thinking disabled, effort medium, no temperature)"
    - "LARGE_LLM and SMALL_LLM each roll back alone; either may be any of Sonnet 5.5, Haiku 5.5, Sonnet 4.6, Haiku 4.5; an unknown model gets no extra settings"
    - "No request forces tool_choice; fiqh classifier and SEA send output_config.format beside effort and still return validated Pydantic objects"
    - "A response whose content is a list of blocks is read correctly at every LLM text site"
    - "When fiqh classification fails, the turn ends with a try-again message on both paths and the general agent never runs; a real OUT_OF_SCOPE_FIQH still reaches it"
    - "A refusal never produces an empty answer or an invented ruling; fiqh disclaimers remain; SSE event types and order are unchanged"
    - "token_bench prices each run by the models it ran on; runs with no recorded model price as Sonnet 4.6 / Haiku 4.5"
  artifacts:
    - path: "core/chat_models.py"
      provides: "anthropic_request_kwargs and bind_json_schema"
      contains: "def anthropic_request_kwargs"
    - path: "core/llm_response.py"
      provides: "Text extraction, refusal detection, stream collector, structured parsing"
      contains: "def extract_text"
    - path: "tests/test_model_settings.py"
      provides: "Offline payload assertions for four models plus unknown"
    - path: "tests/test_llm_failure_handling.py"
      provides: "Fail-closed routing and refusal tests through chat_agent and the pipelines"
  key_links:
    - from: "agents/core/chat_agent.py"
      to: "core/chat_models.py"
      via: "ChatAnthropic(**anthropic_request_kwargs(agent_model, temperature=...))"
      pattern: "anthropic_request_kwargs"
    - from: "modules/fiqh/classifier.py"
      to: "agents/core/chat_agent.py"
      via: "CLASSIFICATION_FAILED category -> exit route -> early_exit_message"
      pattern: "CLASSIFICATION_FAILED"
    - from: "core/pipeline_langgraph.py"
      to: "core/llm_response.py"
      via: "StreamTextCollector in both astream loops"
      pattern: "StreamTextCollector"
---

<objective>
Move LARGE_LLM to claude-sonnet-5-5 and SMALL_LLM to claude-haiku-5-5, with behaviour close to today and either model able to roll back alone.

Purpose: several things this repo does today are 400s or crashes on the 5.5 models (forced tool_choice, temperature, string-only content), and a failing fiqh classifier would silently bypass FAIR-RAG.
Output: four local commits (DEE-72), one per task, with tests. The default model IDs switch in the last commit, so no intermediate commit runs 5.5 models through code that would 400 on them.
</objective>

<ground_rules>
From 261125-ocd-CONTEXT.md; they override any GSD default:
- Stay on feat/sonnet-5-5-migration. Each task ends in exactly one local commit, after its verify passes or after the part that cannot run is recorded. Subject prefix "DEE-72: " then the type; the message's last line is: Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
- Stage by explicit path only (never git add -A, git add . or commit -a). Before each commit check that git diff --cached --name-only lists only that task's files, and never CLAUDE.md. Pass the message with git commit -F - . Do not stage the .planning directory; leave it for the orchestrator.
- Do not push, open a PR, touch Linear, rebase, merge, or amend existing history. Do not edit STATE.md or ROADMAP.md.
- Do not edit CLAUDE.md (it has the user's own uncommitted edits) or .env. Do not edit scripts/translate_references.py or scripts/translate_references_claude_cli.py. Do not modify venv or installed packages. Leave other docs (README, documentation/) alone; report stale lines.
- No live API calls. Run tests as: env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 $PY -m pytest ... -p no:cacheprovider --disable-socket --allow-unix-socket
- PY is the interpreter the orchestrator supplies (another agent is building a working test environment). Without one use venv/bin/python. In that venv, anything importing agents.core.chat_agent, modules.retrieval, or the pipeline dies on a transformers import. Do not diagnose or work around that in repo files. A throwaway plugin in the scratchpad that stubs modules.embedding.embedder in sys.modules is allowed for checking your own work; say so if you used it.
- Baseline before changes, with the command above in venv: 68 failed, 106 passed, 1 skipped, 11 deselected, 19 errors. Record failing test IDs BEFORE editing so the after-run can be compared by ID.
- DEE-60: no per-request value in cached prefixes; do not change AGENT_SYSTEM_PROMPT, tool schemas/docstrings, or any prompt text. Agent loop stays append-only.
</ground_rules>

<context>
@.planning/quick/261125-ocd-migrate-large-llm-to-claude-sonnet-5-5/261125-ocd-CONTEXT.md
@core/chat_models.py
@core/token_telemetry.py
@agents/core/chat_agent.py
@core/pipeline_langgraph.py

<verified_facts>
Checked offline against pinned anthropic 0.92.0 / langchain-anthropic 0.3.22 with an httpx mock transport:
- anthropic.transform_schema(FiqhCategory / SEAResult) gives schemas with additionalProperties false at every object, enums preserved, SEAResult using $defs/$ref.
- model.bind(output_config={...}) REPLACES model_kwargs["output_config"] (shallow merge), dropping effort. Binding {**model_kwargs output_config, "format": {...}} keeps both. The result reaches the wire on the non-beta endpoint with no tool_choice and no beta header.
- thinking={"type":"between_tools"} and {"type":"disabled"} both reach the payload; neither triggers LangChain's special "enabled" handling.
- Non-streaming refusal: response_metadata["stop_reason"] == "refusal"; content is [] when empty, a str when one partial text block.
- Streaming refusal: the LAST chunk (message_delta) has content "" and response_metadata["stop_reason"] == "refusal"; earlier chunks have no stop_reason.
- Streaming thinking deltas arrive as list content ([{"type":"thinking",...}]) among str text chunks, so joining raw chunk.content would fail.
- Agent loop: thinking + tool_use blocks round-trip unchanged through _format_messages, thinking first, signature kept; bind_tools without tool_choice sends none.
</verified_facts>

<interfaces>
core/config.py (new, env-backed): SONNET_5_5_EFFORT="high", HAIKU_5_5_EFFORT="medium"

core/chat_models.py (new):
  anthropic_request_kwargs(model: str, *, temperature: float | None = None) -> dict   # ChatAnthropic ctor kwargs
  bind_json_schema(model, schema: type[BaseModel])                                    # Runnable returning AIMessage

core/llm_response.py (new; imports no app module):
  extract_text(value) -> str                  # None, str, message/chunk, or block list; never strips
  is_refusal(message) -> bool
  answer_text(message) -> str                 # stripped; raises LLMRefusalError / LLMEmptyResponseError
  parse_structured(message, schema) -> schema # answer_text then schema.model_validate_json
  class LLMNoAnswerError(RuntimeError); LLMRefusalError and LLMEmptyResponseError subclass it
  class StreamTextCollector: feed(chunk) -> str; .text: str; .refused: bool
  LLM_REFUSAL_MESSAGE, LLM_EMPTY_MESSAGE, INCOMPLETE_ANSWER_NOTICE

modules/fiqh/classifier.py (new): CLASSIFICATION_FAILED = "CLASSIFICATION_FAILED"   # not in FiqhCategory or VALID_CATEGORIES
modules/fiqh/generator.py (new): GENERATION_FAILED_MESSAGE   # existing "I was unable to generate an answer..." text, no disclaimer
agents/prompts/agent_prompts.py (new): EARLY_EXIT_FIQH_UNAVAILABLE
</interfaces>
</context>

<tasks>

<task type="auto" tdd="true">
  <name>Task 1: Per-model request settings and the response helper</name>
  <files>core/config.py, core/chat_models.py, core/llm_response.py, core/prompt_templates.py, agents/core/chat_agent.py, tests/test_model_settings.py, tests/test_llm_response.py</files>
  <behavior>
    Payloads via _get_request_payload with monkeypatched core.config.LARGE_LLM / SMALL_LLM, for every getter. Expected per model:
    - claude-sonnet-5-5: thinking exactly {"type":"between_tools"}, output_config {"effort":"high"}; no temperature/top_p/top_k/tool_choice/betas
    - claude-haiku-5-5: thinking exactly {"type":"disabled"}, output_config {"effort":"medium"}; none of the rest
    - claude-sonnet-4-6 and claude-haiku-4-5-20251001 (and bare claude-haiku-4-5): no thinking, no output_config; temperature only where asked (translator 0, agent 0.7)
    - unknown id such as claude-opus-4-6: no thinking, output_config or temperature
    - cross pairings: LARGE_LLM=haiku-5-5 with SMALL_LLM=sonnet-5-5, and each slot rolled back alone
    - effort env override is honoured; an invalid one ("xhigh", "max", "bogus") raises ValueError at config load
    - bind_json_schema payload has format and, on 5.5, effort too; no tools or tool_choice
    - extract_text: None, str, [], text+thinking list (text only, joined without separator), str items in list, message, chunk, MagicMock content -> ""
    - is_refusal is False when response_metadata is missing or not a dict (existing tests use MagicMock / SimpleNamespace)
    - answer_text raises on refusal even with partial text, and on blank; StreamTextCollector handles the mixed thinking/text stream and the refusal final chunk
    - wire level: through httpx.MockTransport (set model.__dict__["_async_client"] to an AsyncAnthropic using it, max_retries=0), ainvoke and astream show the refusal shapes in verified_facts
  </behavior>
  <action>
Effort settings: SONNET_5_5_EFFORT and HAIKU_5_5_EFFORT in core/config.py, keyed by model rather than by slot because either env var may name either model. Accept only low/medium/high (thinking-off requires high or below); empty means default; otherwise raise ValueError like the existing startup guards.

core/chat_models.py: anthropic_request_kwargs holds one small table covering the four models (Haiku 4.5 matched with and without its date suffix, the rest exactly). Anything not in the table returns an empty dict, so no temperature either: omitting a setting is always valid, sending a wrong one is a 400. Return effort through model_kwargs output_config, with fresh dicts on every call. Read effort from core.config at call time. Route all five getters through one private builder that uses this function; max_retries and the 60s timeout stay as they are. Translator passes temperature=0 to the function and returns the ChatAnthropic directly instead of .bind. max_tokens: generator 8000, SEA 6000, translator 2048, enhancer 1024 (summary and primer share it; non-Latin scripts and primer JSON are what could hit 512), classifier stays 2048 (outputs are tiny). Rewrite the docstrings that state old caps or prefix minimums (the 1024-token note and the SEA 4096 note). bind_json_schema builds the schema with anthropic.transform_schema and merges into the model's existing output_config; tolerate a model whose model_kwargs is not a dict so test doubles work.

core/llm_response.py: create per the interfaces. Keep the user-facing strings short, English, no emojis. INCOMPLETE_ANSWER_NOTICE begins with a blank line and says the answer above could not be completed and should not be relied on.

agents/core/chat_agent.py, _create_llm_with_tools only: keep constructing ChatAnthropic by that module-level name (tests/conftest_async_stubs.py patches it), replace the temperature argument with the settings from anthropic_request_kwargs for self.config.model.agent_model and self.config.model.temperature. Agent max_tokens stays 4096 (it emits tool calls, and it is client-overridable).

core/prompt_templates.py around 204 and 228, comments only: the 4096 reason is Haiku 4.5's; Haiku 5.5 and Sonnet 5.5 have a 512 minimum. State that it stays uncached for now because the roughly 330-token (by the existing comment, old tokenizer) prompt is estimated at about 430 on the new one, below 512. Do not add caching.
  </action>
  <verify>
    <automated>env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 ${PY:-venv/bin/python} -m pytest tests/test_model_settings.py tests/test_llm_response.py tests/test_translator_async.py -q -p no:cacheprovider --disable-socket --allow-unix-socket</automated>
  </verify>
  <done>All new tests pass; no request setting is decided outside anthropic_request_kwargs in app code; the agent-constructor payload is covered in Task 3's file because chat_agent does not import in the current venv. Committed as "DEE-72: feat: add per-model Anthropic request settings and response helper".</done>
</task>

<task type="auto" tdd="true">
  <name>Task 2: Structured output and safe text reading in modules and services</name>
  <files>modules/fiqh/classifier.py, modules/fiqh/sea.py, modules/fiqh/decomposer.py, modules/fiqh/filter.py, modules/fiqh/refiner.py, modules/fiqh/generator.py, modules/classification/classifier.py, modules/translation/translator.py, modules/enhancement/enhancer.py, modules/generation/generator.py, modules/generation/stream_generator.py, agents/core/universal_memory_agent.py, agents/core/memory_consolidator.py, services/summary_service.py, services/primer_service.py, tests/test_fiqh_classifier.py, tests/test_fiqh_sea.py, tests/test_llm_response.py, tests/test_llm_failure_handling.py</files>
  <behavior>
    - classifier sync and async: valid JSON returns the category; exception, refusal, invalid JSON, or a category outside the Literal returns CLASSIFICATION_FAILED and never raises
    - SEA sync and async: valid JSON gives an SEAResult; exception, refusal, truncated JSON gives the INSUFFICIENT fallback
    - fiqh_classifier and fiqh_sea telemetry is recorded even when parsing then fails
    - both payloads contain output_config.format plus effort on 5.5, only format on 4.6, never tool_choice
    - fiqh generator on refusal or empty: GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER, no Sources section
    - decomposer, filter, refiner, translator, enhancer on refusal: their existing fallbacks (original query, all docs, original query, original text, original query)
    - list content is parsed correctly by each of these
    - modules/generation, services and the memory agents do not import in the current venv; put their tests in tests/test_llm_failure_handling.py (created here, extended in Task 3)
  </behavior>
  <action>
Classifier and SEA: replace with_structured_output with bind_json_schema, keep @anthropic_retry around the model call only, record_llm_usage("fiqh_classifier" / "fiqh_sea", response) right after it, then parse_structured outside the retry. The async paths no longer need UsageCallbackHandler; leave that class and its tests alone and fix only the comment here. Keep FiqhCategory, VALID_CATEGORIES (six entries) and SYSTEM_PROMPT unchanged. Log refusals distinctly from other failures, without the query text.

Other fiqh modules: use answer_text(response) inside the existing try blocks so refusal and empty reach the existing fallbacks. In generator.py extract GENERATION_FAILED_MESSAGE from the duplicated literal and keep the disclaimer appended.

modules/classification/classifier.py: use extract_text. On refusal: the bool fiqh classifiers return True (legacy pipeline then gives its existing "consult a qualified scholar" reply instead of generating), the bool non-Islamic classifiers return False, aclassify_intent returns "islamic" (its existing fallback; fiqh classification still runs next and fails closed). Comment each choice briefly.

Translator and enhancer: refusal or empty returns the input text (enhancer: query; elaboration enhancer: selected_text). Drop response.content from the enhancer print.

modules/generation/generator.py: refusal returns LLM_REFUSAL_MESSAGE, empty returns LLM_EMPTY_MESSAGE. stream_generator.py: in all three loops use StreamTextCollector, yield feed()'s str (skip empty), and after the loop yield LLM_REFUSAL_MESSAGE / LLM_EMPTY_MESSAGE if there was no text, or INCOMPLETE_ANSWER_NOTICE if refused after some text. Keep the trim and memory scheduling as they are.

Memory agents: read text once (empty string on refusal) so json.loads fails into the existing JSONDecodeError fallbacks; change the debug slices that index response.content to use that text. summary_service: on refusal return without storing anything, after recording usage. primer_service: both paths; refusal parses as an empty string, giving the existing insufficient-bullets fallback, and nothing is cached. Streamed llm_chunk content must always be a str.

Tests: rewrite the mocks in test_fiqh_classifier.py and test_fiqh_sea.py to return an AIMessage with JSON content from the bound model. test_returns_out_of_scope_on_exception now expects CLASSIFICATION_FAILED; test_never_raises accepts it; test_uses_with_structured_output becomes an assertion that the bound output_config carries a json_schema format and with_structured_output is not called. Identity assertions (result is expected) become equality.
  </action>
  <verify>
    <automated>env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 ${PY:-venv/bin/python} -m pytest tests/test_fiqh_classifier.py tests/test_fiqh_sea.py tests/test_fiqh_generator.py tests/test_fiqh_decomposer.py tests/test_fiqh_filter.py tests/test_fiqh_refiner.py tests/test_translator_async.py tests/test_llm_response.py -q -p no:cacheprovider --disable-socket --allow-unix-socket; test -z "$(grep -rnE 'response\.content|chunk\.content|getattr\((chunk|response), "content"|\.with_structured_output\(' modules services agents/core/universal_memory_agent.py agents/core/memory_consolidator.py --include=*.py | grep -v ':[0-9]*: *#')" && echo GREP_OK</automated>
  </verify>
  <done>Tests pass, GREP_OK prints, and no listed module reads model content except through core.llm_response. Committed as "DEE-72: feat: use JSON-schema structured output and safe text reading".</done>
</task>

<task type="auto" tdd="true">
  <name>Task 3: Fail-closed classification and refusal handling in the agent and pipelines</name>
  <files>agents/core/chat_agent.py, agents/prompts/agent_prompts.py, core/pipeline_langgraph.py, tests/test_llm_failure_handling.py, tests/test_fiqh_integration.py</files>
  <behavior>
    - agent constructor payload: 5.5 models send no temperature, thinking and effort are right; agent_model=claude-sonnet-4-6 sends temperature 0.7 and no thinking/effort; tools present, no tool_choice; second-iteration payload is an exact prefix extension of the first when the AI message holds thinking + tool_use blocks
    - node: aclassify_fiqh_query returning CLASSIFICATION_FAILED, or raising, gives fiqh_category CLASSIFICATION_FAILED and is_fiqh False
    - router: VALID_* -> fiqh; OUT_OF_SCOPE_FIQH -> continue; UNETHICAL, CLASSIFICATION_FAILED, "" and any unknown value -> exit
    - streaming with failed classification: one response_chunk with EARLY_EXIT_FIQH_UNAVAILABLE, response_end, done; no "Fiqh query detected" status, no tool status, agent LLM never called
    - non-streaming with failed classification: response equals the same message, agent LLM never called
    - generator refusal, streaming: hadith path non-empty answer; fiqh path GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER and no Sources; after partial text the notice, then (fiqh) existing Sources, warning, disclaimer; persisted text equals the streamed text (stripping aside)
    - generator refusal, non-streaming: same for both response nodes; planner refusal ends the turn with LLM_REFUSAL_MESSAGE on both paths and the refused message is not in state["messages"]
    - early-exit LLM refusal falls back to the existing constants
    - SSE event-type sequence for a refused turn equals that of the same normal turn
  </behavior>
  <action>
agent_prompts.py: add EARLY_EXIT_FIQH_UNAVAILABLE, one or two sentences: cannot check this question right now, please try again in a moment. Static, no LLM call. Nothing else in the file changes.

chat_agent.py classification node: a CLASSIFICATION_FAILED result and the except block both set fiqh_category to the constant with is_fiqh False and append to errors (the append already exists in the except block). Router: make it an allowlist, where only OUT_OF_SCOPE_FIQH continues and everything not VALID_* exits. This deliberately changes "" from continue to exit: in production "" reaches the router only for casual/non-Islamic turns, which exit earlier. Early-exit node: the final fallthrough ("Unable to process the query.", which set no early_exit_message) becomes EARLY_EXIT_FIQH_UNAVAILABLE in both final_response and early_exit_message.

chat_agent.py text sites: the three early-exit replies, _generate_response_node and _generate_fiqh_response_node use answer_text after record_llm_usage. In _generate_response_node a refusal gives LLM_REFUSAL_MESSAGE and empty gives LLM_EMPTY_MESSAGE, with response_generated True; other exceptions keep the existing text. In _generate_fiqh_response_node LLMNoAnswerError gives GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER; other exceptions keep the existing text. Replace len(response.content) with the length of the text.

_agent_node: after usage and cache totals are recorded, if is_refusal(response) do not append it; set should_end, final_response and early_exit_message to LLM_REFUSAL_MESSAGE and add an errors entry. Do this even when documents were already retrieved. In _filter_spurious treat content [] like "" (5.5 can return an empty list); never drop messages holding thinking blocks or tool calls. Leave _sweep_cache_markers alone: it only removes cache_control, which thinking blocks do not carry.

pipeline_langgraph.py: both astream loops use StreamTextCollector beside StreamUsageTracker, emitting feed()'s text when non-empty. Fiqh, after the loop: no text means emit GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER and skip Sources and the warning; refused with text means emit INCOMPLETE_ANSWER_NOTICE and add it to answer_text, then the existing post-processing. General path: no text means LLM_REFUSAL_MESSAGE or LLM_EMPTY_MESSAGE; refused with text means the notice. Always response_end after. Keep the reference events and history append exactly as now. Already-streamed partial text cannot be withdrawn without changing the SSE contract, so streamed and stored text stay identical and carry the notice. Import CLASSIFICATION_FAILED nowhere here; the early_exit_message branch already handles it.

tests/test_fiqh_integration.py: test_out_of_scope_routes_to_exit contradicts current code (OUT_OF_SCOPE continues); split it into OUT_OF_SCOPE -> continue and UNETHICAL -> exit. test_empty_category_routes_to_continue becomes exits. Put tests that import chat_agent or the pipeline only in test_llm_failure_handling.py so the Task 1 files stay runnable in the current venv. No network: fake models or httpx.MockTransport.
  </action>
  <verify>
    <automated>env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 ${PY:-venv/bin/python} -m pytest tests/test_llm_failure_handling.py tests/test_fiqh_integration.py tests/test_dee12_personality.py tests/test_chat_agent_async.py tests/test_sse_event_order_snapshot.py tests/test_pipeline_realtime_fiqh_sse.py tests/test_token_phase1.py tests/test_token_phase3.py -q -p no:cacheprovider --disable-socket --allow-unix-socket --continue-on-collection-errors; test -z "$(grep -nE 'response\.content|chunk\.content|getattr\(chunk, "content"' agents/core/chat_agent.py core/pipeline_langgraph.py)" && echo GREP_OK</automated>
  </verify>
  <done>In a working environment the new tests pass and no test outside the deliberately changed ones fails that passed before. If only the current venv is available, state plainly which of these files could not run; do not claim them as passing. Syrupy snapshots unchanged. Committed as "DEE-72: feat: fail closed on fiqh classification errors and handle refusals".</done>
</task>

<task type="auto" tdd="true">
  <name>Task 4: Bench pricing, hikmah script, default switch, and full regression</name>
  <files>scripts/token_bench.py, scripts/hikmah_generation/generate_hikmah_tree.py, core/pipeline_langgraph.py, core/config.py, .env.example, agents/config/agent_config.py, api/chat.py, tests/test_token_bench_pricing.py, tests/test_model_settings.py</files>
  <behavior>
    - site cost: Sonnet 5.5 $2/$10, cache read 0.05x ($0.10), write 1.25x ($2.50); Haiku 5.5 $0.10/$0.50, read 0.1x, write 1.25x; Sonnet 4.6 $3/$15 and Haiku 4.5 $1/$5 with 0.1x read, 1.25x write
    - a run or turn with no recorded models prices exactly as before (4.6 / Haiku 4.5)
    - small-model sites use the small model, all others the large one; either slot may hold any priced model
    - unknown model: a printed warning, base 5.5 price of that slot, and the model actually used for pricing recorded; never a crash after a paid run
    - judge model is a constant unaffected by LARGE_LLM
    - with LARGE_LLM and SMALL_LLM absent from the environment (subprocess with dotenv loading disabled), core.config gives claude-sonnet-5-5 and claude-haiku-5-5, and ModelConfig follows LARGE_LLM
  </behavior>
  <action>
token_bench.py: replace the family price map and the shared cache multiplier with a per-model table (input, output, cache-read multiplier, cache-write multiplier); match Haiku 4.5 with or without date suffix. Replace HAIKU_SITES with SMALL_LLM_SITES = enhancer and history_summarizer (both use get_enhancer_model; no recorded run contains history_summarizer, so old numbers do not move). Pass the run's models through _site_cost_usd, _aggregate and _usage_table_md. The server is the only reliable source of the models it used, so _maybe_usage_sse adds a "models" object {"large", "small"} read from core.config to the debug-only usage event; _drive_turn stores it and run_bench writes it at payload top level. Missing means legacy pricing. Haiku 5.5 is priced at its up-to-100K-token tier; print a warning if any small- or large-slot Haiku 5.5 site averages more than 100K prompt tokens per call (aggregates cannot show per-call size). Do not rewrite documentation/token_baseline.md. Update the module docstring.

Judge: JUDGE_MODEL = "claude-sonnet-4-6", the model past verdicts used, so old and new comparisons stay consistent. Its call (max_tokens 500, no thinking, effort, temperature) is valid for 4.6 and already reads text blocks only; leave its shape. Report that 4.6 availability was not checked live.

generate_hikmah_tree.py: the default path and the pinned sonnet/opus paths all build ChatAnthropic with anthropic_request_kwargs(model) (empty for 4.6 without temperature and for Opus); max_tokens 8000 on the default path only. Use core.llm_response at the four response.content sites and the word count. JSON helpers treat a refusal as a parse failure (existing retry). llm_enrich_page on refusal or empty returns the draft content with a printed warning, so a page is never blanked. The pinned menu choices and labels stay.

Default switch, last: core/config.py LARGE_LLM to claude-sonnet-5-5 and SMALL_LLM to claude-haiku-5-5; same two in .env.example, plus the two optional effort vars commented with their defaults. In agents/config/agent_config.py replace the claude-sonnet-4-6 fallbacks, and extend the temperature description to say it is ignored by models that reject sampling parameters. Update the api/chat.py docstring example.

Then run the whole suite before/after comparison by test ID.
  </action>
  <verify>
    <automated>env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 ${PY:-venv/bin/python} -m pytest tests/test_token_bench_pricing.py -q -p no:cacheprovider --disable-socket --allow-unix-socket && ${PY:-venv/bin/python} -c "import ast;[ast.parse(open(f).read()) for f in ('scripts/token_bench.py','scripts/hikmah_generation/generate_hikmah_tree.py')]" && env ANTHROPIC_API_KEY=offline PINECONE_API_KEY=offline SENTRY_DSN= PYTHONDONTWRITEBYTECODE=1 ${PY:-venv/bin/python} -m pytest tests -q -p no:cacheprovider --disable-socket --allow-unix-socket --continue-on-collection-errors | tail -100</automated>
  </verify>
  <done>Pricing tests pass; no newly failing test ID compared with the recorded baseline; collection errors not increased; uncollected files listed. Committed as "DEE-72: feat: switch defaults to Sonnet 5.5 and Haiku 5.5, update bench pricing".</done>
</task>

</tasks>

<threat_model>
## Trust Boundaries

| Boundary | Description |
|----------|-------------|
| user query -> classifier -> router | decides whether a fiqh/unethical query may reach the general agent |
| client config -> agent_model/temperature | client-controlled request settings |
| model output -> parser/SSE/history | untrusted shape and stop reason |

## STRIDE Threat Register

| Threat ID | Category | Component | Disposition | Mitigation Plan |
|-----------|----------|-----------|-------------|-----------------|
| T-ocd-01 | Elevation of privilege | _route_after_fiqh_check | mitigate | allowlist: only OUT_OF_SCOPE_FIQH continues; failure exits |
| T-ocd-02 | Tampering | structured output | mitigate | Pydantic validation after JSON schema; invalid output fails closed |
| T-ocd-03 | Denial of service | client agent_model override | mitigate | unknown models get no extra settings, so none cause a 400 |
| T-ocd-04 | Repudiation | refused partial fiqh answer | mitigate | notice, Sources and disclaimer appended; stored text equals streamed text |
| T-ocd-05 | Denial of service | fail-closed on classifier outage | accept | user sees try-again; preferred to an ungrounded ruling |

No package installs in this plan.
</threat_model>

<verification>
- The regression run in Task 4, compared by test ID with the recorded baseline.
- git diff --name-only b36dc8b HEAD lists only files_modified; git status --short then shows only the CLAUDE.md edit and this quick directory; git log b36dc8b..HEAD shows four DEE-72 commits, each with the co-author line; git diff CLAUDE.md is byte-identical to before (record its checksum first).
- grep -rn "claude-sonnet-4-6\|claude-haiku-4-5" over app code (not tests, docs, scripts) matches only the settings table in core/chat_models.py and comments.
</verification>

<success_criteria>
Every item under Required outcome and the Haiku addendum in CONTEXT.md is met and covered by a test, or is named in the final report as unrun with the reason.
</success_criteria>

<report_to_user>
The executor's final message must include:
1. Changing code defaults does not migrate a deployment: the local .env sets both models to the old IDs, and .github/workflows/deploy-dev.yml writes LARGE_LLM and SMALL_LLM from GitHub secrets. Both need updating by the user. If those secrets are unset the workflow writes empty values, and os.getenv then returns "" rather than the default.
2. Timeout risk: non-streaming generation must finish inside 60s. 8000 tokens in 60s needs about 133 tokens/s, so long non-streaming answers (/chat/agentic, SEA at 6000) may time out where they used to truncate, and each logical call can retry up to six times. Streaming is not affected the same way, since the read timeout applies between chunks.
3. Failing closed makes the classifier a single point of failure for every Islamic-intent question.
4. Translator is no longer temperature 0 and the agent no longer 0.7 on 5.5.
5. Not verified live: every [GUIDE] fact, structured output on each of the four models, judge model availability. A first call per JSON schema may be slower.
6. Stale doc lines: CLAUDE.md (LLM defaults, "LLM Provider", "defaults to claude-sonnet-4-6"), README.md, documentation/CHATBOT.md, documentation/DEPLOYMENT.md, agents/README_LANGGRAPH.md, IMPLEMENTATION_SUMMARY.md.
7. Enhancer caching: estimated about 430 tokens on the new tokenizer, below 512, so still not worth it; not measured.
8. Pre-existing and left alone: non-streaming turns that end on an agent error or max iterations return response null (final_response is None in state, so the .get default does not apply).
</report_to_user>

<output>
Write 261125-ocd-SUMMARY.md in this quick directory, with the four commit hashes. Do not stage it.
</output>

<orchestrator_amendments>
These override the tasks above where they differ.
1. Timeout (Task 1): the generator getter uses a 120s timeout; every other getter and the agent keep 60s. Reason: an answer that fit in 4096 tokens on 4.6 is about 5,300 tokens on 5.5, which can exceed 60s on the non-streaming path and would turn working answers into retried timeouts. gunicorn allows 180s. Cover it with a test and drop the generator part of report item 2.
2. Leave GSD STATE.md updates and the .planning commit to the orchestrator.
</orchestrator_amendments>
