# DEE-61 — `effort_level` request option (API contract)

Applies to `POST /chat/stream/agentic` and `POST /chat/agentic`.

## Field

| Field          | Type   | Required | Default  | Values            |
| -------------- | ------ | -------- | -------- | ----------------- |
| `effort_level` | string | no       | `"high"` | `"high"`, `"quick"` |

- Omitted or `null` → `"high"` (today's behaviour, unchanged).
- Matching ignores case, surrounding whitespace and `-` / `_` / space separators,
  so the UI labels are accepted as-is: `"High effort"`, `"high_effort"` → `high`;
  `"Quick response"`, `"quick_response"`, `"QUICK"` → `quick`.
- Any other value (unknown text, empty / blank string, a boolean, a number) is
  rejected with **HTTP 422** (standard FastAPI validation error body). It is never
  silently defaulted.
- Top-level field only. An `effort_level` placed inside `config` is ignored.
- Per request: nothing is stored. A chat can switch between `high` and `quick`
  on every message.

## Behaviour

`high` — the answer you get today.

`quick` — a faster, cheaper, straight-to-the-point answer for non-fiqh questions:

- one retrieval round with fewer references (at most 3 Shia, 1 Sunni, 2 Quran/Tafsir);
- lower model effort (never below `medium`);
- a short answer: about 150 words (at most about 200), direct answer first, built
  on the best reference (one when it settles the question, never more than three),
  no headings or long lists, one suggested follow-up question.

Quality rules do not change: the answer is grounded in the retrieved references,
in the same tone, from the Twelver Shia perspective, in the requested language.

**Fiqh exemption:** if the question is classified as a fiqh (Sistani ruling)
question, it always runs at `high`, whatever `effort_level` says. The response
does not say which level was used.

## SSE / response shape

Unchanged. Same events (`status`, `response_chunk`, `response_end`,
`hadith_references`, `quran_references`, `fiqh_references`, `error`, `done`) and
the same payloads. A quick answer usually has fewer `status` steps and fewer
references.

## Example

```http
POST /chat/stream/agentic
Content-Type: application/json
Authorization: Bearer <token>

{
  "user_query": "What did Imam Ali say about patience?",
  "session_id": "user42:thread-7",
  "language": "english",
  "effort_level": "quick"
}
```

Invalid value:

```json
{ "user_query": "...", "session_id": "...", "language": "english", "effort_level": "turbo" }
```

→ `422 Unprocessable Entity`, `detail[0].loc == ["body", "effort_level"]`.

## Server settings

`QUICK_SONNET_5_5_EFFORT` (default `medium`; `medium` or `high` only) sets the
Sonnet 5.5 model effort used for quick requests. Benchmark quick vs high with
`python scripts/token_bench.py --label <name> --effort-level quick`.
